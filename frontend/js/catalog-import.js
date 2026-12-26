const { createApp, ref, reactive, computed, watch, onMounted, nextTick } = Vue;

createApp({
    render: window.elunaviRenders['catalog_import.html'],
    setup() {
        const sections = [
            { key: 'rooms', label: 'Кабинеты', description: 'Названия и вместимость в группах' },
            { key: 'teachers', label: 'Преподаватели', description: 'Имена, нагрузка и закреплённые кабинеты' },
            { key: 'groups', label: 'Группы', description: 'Номера, курсы и недельная нагрузка' },
            { key: 'terms', label: 'Семестры', description: 'Даты учебных периодов каждой группы' },
            { key: 'plans', label: 'Учебные планы', description: 'Предметы, часы и назначения преподавателей' },
        ];
        const labels = Object.fromEntries(sections.map(item => [item.key, item.label]));
        const rowStatus = { create: 'Новая запись', link: 'Добавить в год', duplicate: 'Уже есть', error: 'Ошибка' };
        const stats = [
            { key: 'create', label: 'Новые записи' }, { key: 'link', label: 'Подключить к году' },
            { key: 'duplicate', label: 'Дубликаты' }, { key: 'error', label: 'Ошибки' },
        ];
        const year = ref(null), loadingYear = ref(true), busy = ref(''), error = ref('');
        const report = ref(null), saved = ref(null), reportHeading = ref(null), feedback = ref(null);
        const filter = ref(''), limit = ref(50);
        const files = reactive({}), reading = reactive({});
        const fileCount = computed(() => Object.keys(files).length);
        const canPreview = computed(() => Boolean(year.value && fileCount.value && !busy.value && !Object.values(reading).some(Boolean)));
        const canApply = computed(() => Boolean(canPreview.value && report.value && !saved.value && !report.value.summary.error
            && (report.value.summary.create || report.value.summary.link)));
        const filteredRows = computed(() => (report.value?.rows || []).filter(row => !filter.value || row.status === filter.value));
        const visibleRows = computed(() => filteredRows.value.slice(0, limit.value));
        watch(filter, () => { limit.value = 50; });
        watch(error, async value => {
            if (value) {
                await nextTick();
                feedback.value?.focus();
            }
        });

        const loadYear = async () => {
            loadingYear.value = true;
            try { year.value = await fetchActiveAcademicYear(); }
            catch (err) { error.value = err.message; }
            finally { loadingYear.value = false; }
        };
        const clearReport = () => { report.value = null; saved.value = null; filter.value = ''; limit.value = 50; };
        const remove = key => { delete files[key]; clearReport(); error.value = ''; };
        const pick = async (key, event) => {
            const file = event.target.files[0];
            event.target.value = '';
            if (!file) return;
            remove(key);
            reading[key] = true;
            try {
                if (!file.name.toLowerCase().endsWith('.csv')) throw new Error('Выберите файл с расширением .csv.');
                if (file.size > 400000) throw new Error('Размер файла должен быть до 400 000 байт.');
                let content;
                try { content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()); }
                catch { throw new Error('Сохраните файл в кодировке UTF-8.'); }
                files[key] = { name: file.name, content };
            } catch (err) { error.value = labels[key] + ' — ' + err.message; }
            finally { reading[key] = false; }
        };
        const request = async (action, revision) => {
            const response = await fetch('/catalog-import/' + action, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    year_id: year.value.id,
                    files: Object.fromEntries(Object.entries(files).map(([key, file]) => [key, file.content])),
                    revision,
                }),
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                if (response.status === 409) {
                    clearReport();
                    await loadYear();
                }
                throw new Error(typeof data.detail === 'string' ? data.detail : 'Операцию не удалось завершить. Повторите попытку.');
            }
            return data;
        };
        const preview = async () => {
            if (!canPreview.value) return;
            clearReport();
            error.value = '';
            busy.value = 'preview';
            try {
                report.value = await request('preview');
                if (report.value.summary.error) filter.value = 'error';
                await nextTick();
                reportHeading.value?.focus();
            } catch (err) { error.value = err.message; }
            finally { busy.value = ''; }
        };
        const apply = async () => {
            if (!canApply.value) return;
            busy.value = 'apply';
            error.value = '';
            try { saved.value = await request('apply', report.value.revision); }
            catch (err) { error.value = err.message; }
            finally { busy.value = ''; }
        };

        onMounted(loadYear);
        return { sections, labels, rowStatus, stats, year, loadingYear, busy, error, report, saved, reportHeading, feedback,
            filter, limit, files, reading, fileCount, canPreview, canApply, filteredRows, visibleRows, remove, pick, preview, apply };
    },
}).mount('#app');
