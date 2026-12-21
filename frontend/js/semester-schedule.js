const { createApp, ref, computed, watch, onMounted } = Vue;

const semesterApp = createApp({
    setup() {
        const years = ref([]);
        const yearId = ref(null);
        const groups = ref([]);
        const settings = ref({});
        const paper = ref('auto');
        const columns = ref(6);
        const organization = ref('');
        const weekdays = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
        const selected = computed(() => groups.value.filter(number => settings.value[number]?.level));
        const storageKey = computed(() => !imported.value && year.value && 'elunavi-semester-export:' + year.value.id + ':' + year.value.name);
        const periods = ref({});
        const start = ref('');
        const end = ref('');
        const reports = ref([]);
        const loading = ref(true);
        const busy = ref('');
        const error = ref('');
        let optionsRequest = 0;

        const imported = ref(null);
        const csvText = ref(null);
        const calendar = computed(() => imported.value ?? year.value);
        const year = computed(() => years.value.find(item => item.id === yearId.value));
        const params = computed(() => {
            if (loading.value || !calendar.value || !selected.value.length || !start.value || !end.value
                || start.value < calendar.value.start_date || end.value > calendar.value.end_date || end.value < start.value) {
                return '';
            }
            const levels = Object.fromEntries(selected.value.map(number => [number, settings.value[number].level]));
            const practice = Object.fromEntries(selected.value.map(number => [number, settings.value[number].days]));
            return JSON.stringify({
                academic_year_id: yearId.value, levels, start_date: start.value, end_date: end.value,
                groups: selected.value, practice, csv_text: csvText.value, paper: paper.value, columns: columns.value, organization: organization.value,
            });
        });

        function saveSettings() {
            if (storageKey.value) localStorage.setItem(storageKey.value, JSON.stringify(settings.value));
        }

        watch(params, () => { reports.value = []; });

        async function fetchReport(url, fallback, init) {
            const response = await fetch(url, init);
            if (!response.ok) {
                const details = await response.json().catch(() => null);
                throw new Error(typeof details?.detail === 'string' ? details.detail : fallback);
            }
            return response;
        }

        function setPeriod(period) {
            start.value = period.start;
            end.value = period.end;
        }

        const selectedPeriod = computed({
            get: () => Object.keys(periods.value).find(number => {
                const period = periods.value[number];
                return start.value === period.start && end.value === period.end;
            }) ?? '',
            set: number => {
                if (periods.value[number]) setPeriod(periods.value[number]);
            },
        });

        async function loadOptions(resetDates) {
            if (!year.value) return;
            const request = ++optionsRequest;
            loading.value = true;
            error.value = '';
            groups.value = [];
            settings.value = {};
            periods.value = {};
            try {
                const response = await fetchReport(
                    '/export/semester-options?' + new URLSearchParams({ academic_year_id: yearId.value }),
                    'Не удалось загрузить список групп.',
                );
                const options = await response.json();
                if (request !== optionsRequest) return;
                groups.value = options.groups;
                let saved = {};
                try { saved = JSON.parse(localStorage.getItem(storageKey.value) || '{}') ?? {}; } catch {}
                settings.value = Object.fromEntries(groups.value.map(number => [
                    number, saved[number] ?? { level: 'sso', days: [] },
                ]));
                periods.value = options.periods;
                if (resetDates) {
                    const ranges = Object.values(periods.value);
                    const today = new Date().toLocaleDateString('sv-SE');
                    setPeriod(ranges.find(period => period.start <= today
                        && period.end >= today) ?? ranges.at(-1)
                        ?? { start: year.value.start_date, end: year.value.end_date });
                }
            } catch (failure) {
                if (request === optionsRequest) error.value = failure.message;
            } finally {
                if (request === optionsRequest) loading.value = false;
            }
        }

        async function importCsv(event) {
            const file = event.target.files[0];
            event.target.value = '';
            if (!file || busy.value || loading.value) return;
            error.value = '';
            if (file.size > 5_000_000) {
                error.value = 'Размер CSV должен быть до 5 МБ.';
                return;
            }
            loading.value = true;
            const request = ++optionsRequest;
            try {
                const text = await file.text();
                const response = await fetchReport('/export/semester-source', 'Не удалось прочитать CSV.', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ csv_text: text }),
                });
                const source = await response.json();
                if (request !== optionsRequest) return;
                csvText.value = text;
                imported.value = { name: file.name, start_date: source.start, end_date: source.end };
                groups.value = source.groups;
                settings.value = Object.fromEntries(source.groups.map(number => [number, { level: 'sso', days: [] }]));
                periods.value = {};
                setPeriod(source);
            } catch (failure) {
                if (request === optionsRequest) error.value = failure.message;
            } finally {
                if (request === optionsRequest) loading.value = false;
            }
        }

        function useDatabase() {
            imported.value = null;
            csvText.value = null;
            loadOptions(true);
        }

        async function runReport(action) {
            const query = params.value;
            if (!query || busy.value) return;
            busy.value = action;
            error.value = '';
            const request = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: query };
            try {
                if (action === 'preview') {
                    const response = await fetchReport('/export/semester-schedule', 'Не удалось построить сетку.', request);
                    const result = await response.json();
                    if (query === params.value) reports.value = result;
                } else {
                    const response = await fetchReport('/export/semester-schedule.' + action, 'Не удалось скачать файл.', request);
                    const url = URL.createObjectURL(await response.blob());
                    const link = document.createElement('a');
                    link.href = url;
                    link.download = /filename="([^"]+)"/.exec(response.headers.get('Content-Disposition') || '')?.[1] || 'schedule.' + action;
                    document.body.append(link);
                    link.click();
                    link.remove();
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                }
            } catch (failure) {
                if (query === params.value) error.value = failure.message;
            } finally {
                busy.value = '';
            }
        }

        onMounted(async () => {
            try {
                const response = await fetchReport('/academic-years/', 'Не удалось загрузить учебные годы.');
                years.value = await response.json();
                yearId.value = (years.value.find(item => item.is_active) ?? years.value[0])?.id ?? null;
                if (yearId.value !== null) await loadOptions(true);
            } catch (failure) {
                error.value = failure.message;
            } finally {
                if (optionsRequest === 0) loading.value = false;
            }
        });

        return {
            years, yearId, year, groups, selected, periods, selectedPeriod, start, end, reports, params, busy, error, loading,
            selectAll: () => {
                for (const number of groups.value) {
                    if (!settings.value[number].level) settings.value[number].level = 'sso';
                }
                saveSettings();
            },
            settings, weekdays, paper, columns, organization, saveSettings, loadOptions, imported, calendar, importCsv, useDatabase, setPeriod, preview: () => runReport('preview'), download: () => runReport('pdf'), downloadCsv: () => runReport('csv'),
            formatDate: value => value.split('-').reverse().join('.'),
            lessonsAt: (cell, slot) => cell.lessons.filter(lesson => lesson.slot === slot),
        };
    },
    render: window.elunaviRenders['semester_schedule.html'],
});
semesterApp.component('date-field', DateField);
semesterApp.mount('#app');
