const { createApp, ref, computed, onMounted, watch } = Vue;
createApp({ render: window.elunaviRenders["algorithm_settings.html"], setup() {
    const activeSettingsSection = ref(null);
    const settingsSections = [
        { id: 'catalog', title: 'Справочники', description: 'База колледжа' },
        { id: 'calendar', title: 'Календарь', description: 'Выходные, перерывы и общие часы' },
        { id: 'schedule', title: 'Расписание', description: 'Сетка, генерация и правила' },
        { id: 'reports', title: 'Отчёты и журнал', description: 'Ведомость и журнал действий' },
    ];
    const subjects = ref([]), groups = ref([]), rules = ref([]), curatorHours = ref([]), years = ref([]), daysOff = ref([]), groupBreaks = ref([]), error = ref(''), notice = ref(''), curatorNotice = ref(''), curatorError = ref(''), scope = ref('course');
    const defaultGridSlots = ref(DEFAULT_GRID_SLOTS);
    const gridSettingsBusy = ref(true), gridSettingsLoaded = ref(false), gridSettingsMessage = ref(''), gridSettingsError = ref('');
    const loadGridSettings = async () => {
        try {
            defaultGridSlots.value = await loadDefaultGridSlots();
            gridSettingsLoaded.value = true;
        } catch (error) {
            gridSettingsError.value = error.message;
        } finally {
            gridSettingsBusy.value = false;
        }
    };
    const saveGridSettings = async () => {
        if (gridSettingsBusy.value || !gridSettingsLoaded.value) return;
        gridSettingsError.value = '';
        gridSettingsMessage.value = '';
        if (!Number.isInteger(defaultGridSlots.value) || defaultGridSlots.value < 1 || defaultGridSlots.value > MAX_GRID_SLOTS) {
            gridSettingsError.value = `Введите целое число от 1 до ${MAX_GRID_SLOTS}.`;
            return;
        }
        gridSettingsBusy.value = true;
        try {
            const settings = await request('/schedule/grid-settings', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ default_slots: defaultGridSlots.value }),
            });
            defaultGridSlots.value = settings.default_slots;
            gridSettingsMessage.value = 'Количество уроков сохранено.';
        } catch (error) {
            gridSettingsError.value = error.message;
        } finally {
            gridSettingsBusy.value = false;
        }
    };
    const generatedDeleteMode = ref('generated'), generatedDeletePassword = ref(''), generatedDeleteError = ref(''), generatedDeleteNotice = ref(''), generatedDeleteBusy = ref(false);
    const deleteYearId = ref(null);
    const deletePeriod = ref('range'), deleteStart = ref(''), deleteEnd = ref(''), deleteTermNumber = ref(null);
    const deleteGroupMode = ref('all'), deleteGroupIds = ref([]), deleteGroupSearch = ref('');
    const deleteYear = computed(() => years.value.find(year => year.id === deleteYearId.value));
    const deleteYearGroups = ref([]), deleteYearTerms = ref([]), deleteYearLoading = ref(false), deleteYearReady = ref(false);
    const deleteTerms = computed(() => [...new Set(deleteYearTerms.value.map(term => term.term_number))].sort((a, b) => a - b));
    watch(deleteYearId, async (id, _, onCleanup) => {
        const controller = new AbortController();
        onCleanup(() => controller.abort());
        deleteTermNumber.value = null;
        deleteGroupIds.value = [];
        deleteYearGroups.value = [];
        deleteYearTerms.value = [];
        deleteYearLoading.value = id !== null;
        deleteYearReady.value = false;
        if (id === null) return;
        try {
            const suffix = `?academic_year_id=${id}`;
            const options = { signal: controller.signal };
            const [selectedGroups, selectedTerms] = await Promise.all([
                request(`/groups/${suffix}`, options), request(`/group-terms/${suffix}`, options),
            ]);
            if (!controller.signal.aborted) {
                deleteYearGroups.value = selectedGroups;
                deleteYearTerms.value = selectedTerms;
                deleteYearReady.value = true;
            }
        } catch (reason) {
            if (!controller.signal.aborted) generatedDeleteError.value = reason.message;
        } finally {
            if (!controller.signal.aborted) deleteYearLoading.value = false;
        }
    });
    const deleteGroups = computed(() => deleteYearGroups.value.filter(group =>
        String(group.number).includes(deleteGroupSearch.value.trim())
    ).sort((a, b) => a.number - b.number));
    const deleteScope = computed(() => ({
        academic_year_id: deleteYearId.value,
        mode: generatedDeleteMode.value,
        ...(deletePeriod.value === 'range' ? { start_date: deleteStart.value, end_date: deleteEnd.value } : {}),
        ...(deletePeriod.value === 'term' ? { term_number: deleteTermNumber.value } : {}),
        ...(deleteGroupMode.value === 'selected' ? { group_ids: [...deleteGroupIds.value] } : {}),
    }));
    const canDeleteSchedule = computed(() => Boolean(deleteYear.value && deleteYearReady.value
        && (deletePeriod.value !== 'term' || deleteTerms.value.includes(deleteTermNumber.value))
        && (deletePeriod.value !== 'range' || (deleteYear.value.start_date <= deleteStart.value
            && deleteStart.value <= deleteEnd.value && deleteEnd.value <= deleteYear.value.end_date))
        && (deleteGroupMode.value === 'all' || deleteGroupIds.value.length)));
    watch(deleteScope, () => {
        generatedDeletePassword.value = '';
        generatedDeleteError.value = '';
        generatedDeleteNotice.value = '';
    }, { flush: 'sync' });
    const calendarMonth = ref('');
    const calendarScope = ref('all'), groupTerms = ref([]), breakRangeStart = ref('');
    const curatorCount = ref(1);
    const curatorForms = ref([{ day_of_week: 1, time_slot: 1, duration: 1 }, { day_of_week: 2, time_slot: 1, duration: 1 }]);
    const form = ref({ subject_name: '', course: 1, group_id: null, term_number: null, weekly_hours: 3, lesson_mode: 'auto' });
    const courses = computed(() => [...new Set(groups.value.map(group => group.course))].sort((a, b) => a - b));
    const termNumbers = computed(() => [...new Set(groupTerms.value.map(term => term.term_number))].sort((a, b) => a - b));
    const activeYear = computed(() => years.value.find(year => year.is_active) || null);
    const activeYearId = computed(() => activeYear.value?.id ?? null);
    const activeYearTerms = computed(() => groupTerms.value.filter(term => term.academic_year_id === activeYearId.value));
    const generationDataLoading = ref(true), generationDataError = ref(''), generationError = ref('');
    const generation = useScheduleGeneration({
        groups, terms: activeYearTerms, selectedAcademicYearId: activeYearId, errorMessage: generationError,
    });
    const localDate = value => `${value.getFullYear()}-${String(value.getMonth() + 1).padStart(2, '0')}-${String(value.getDate()).padStart(2, '0')}`;
    const selectedMonth = computed(() => new Date(`${calendarMonth.value || activeYear.value?.start_date?.slice(0, 7) || new Date().toISOString().slice(0, 7)}-01T00:00:00`));
    const calendarTitle = computed(() => selectedMonth.value.toLocaleDateString('ru-RU', { month: 'long', year: 'numeric' }));
    const selectedGroup = computed(() => groups.value.find(group => String(group.id) === calendarScope.value) || null);
    const selectedGroupTerms = computed(() => activeYear.value && selectedGroup.value ? groupTerms.value.filter(term => Number(term.group_id) === Number(selectedGroup.value.id) && Number(term.academic_year_id) === Number(activeYear.value.id)) : []);
    const calendarDays = computed(() => {
        const month = selectedMonth.value, first = new Date(month.getFullYear(), month.getMonth(), 1), offset = (first.getDay() + 6) % 7, count = new Date(month.getFullYear(), month.getMonth() + 1, 0).getDate();
        return Array.from({ length: offset + count }, (_, index) => {
            if (index < offset) return null;
            const date = new Date(month.getFullYear(), month.getMonth(), index - offset + 1), value = localDate(date);
            const sunday = date.getDay() === 0, saturday = date.getDay() === 6;
            const commonOff = daysOff.value.some(item => item.day_date === value);
            const selected = groupBreaks.value.some(item => item.day_date === value);
            const inYear = activeYear.value && value >= activeYear.value.start_date && value <= activeYear.value.end_date;
            if (calendarScope.value === 'all') return { value, number: date.getDate(), sunday, commonOff, off: commonOff, outside: !inYear || sunday };
            const inTerm = selectedGroupTerms.value.some(term => value >= term.start_date && value <= term.end_date);
            const noSaturdayClasses = !selectedGroup.value?.has_saturday && saturday;
            return { value, number: date.getDate(), sunday, commonOff, selected, rangeStart: breakRangeStart.value === value, outside: !inTerm || sunday || noSaturdayClasses || commonOff };
        });
    });
    const request = async (url, options = {}) => { const response = await fetch(url, options); if (!response.ok) { const body = await response.json().catch(() => ({})); throw new Error(body.detail || 'Операция не выполнена'); } return response.json(); };
    const loadGroupBreaks = async () => {
        groupBreaks.value = [];
        if (!activeYear.value || !selectedGroup.value) return;
        groupBreaks.value = await request(`/group-break-days/?group_id=${selectedGroup.value.id}&academic_year_id=${activeYear.value.id}`);
    };
    const selectCalendarScope = async () => {
        breakRangeStart.value = '';
        if (calendarScope.value === 'all') { groupBreaks.value = []; return; }
        calendarMonth.value = selectedGroupTerms.value[0]?.start_date?.slice(0, 7) || activeYear.value?.start_date?.slice(0, 7) || '';
        try { await loadGroupBreaks(); } catch (err) { error.value = err.message; }
    };
    const load = async () => {
        error.value = '';
        generationDataLoading.value = true;
        const [yearResult, ruleResult, curatorResult] = await Promise.allSettled([
            request('/academic-years/'), request('/algorithm-rules/'), request('/curator-hours/'),
        ]);
        years.value = yearResult.status === 'fulfilled' ? yearResult.value : [];
        const suffix = `?academic_year_id=${activeYearId.value}`;
        const [subjectResult, groupResult, termResult] = await Promise.allSettled(activeYear.value ? [
            request(`/subjects/${suffix}`), request(`/groups/${suffix}`), request(`/group-terms/${suffix}`),
        ] : [[], [], []]);
        subjects.value = subjectResult.status === 'fulfilled' ? subjectResult.value : [];
        groups.value = groupResult.status === 'fulfilled' ? groupResult.value : [];
        rules.value = ruleResult.status === 'fulfilled' ? ruleResult.value : [];
        curatorHours.value = curatorResult.status === 'fulfilled' ? curatorResult.value : [];
        groupTerms.value = termResult.status === 'fulfilled' ? termResult.value : [];
        generationDataError.value = [groupResult, yearResult, termResult].some(result => result.status === 'rejected')
            ? 'Не удалось загрузить данные для генерации. Обновите страницу.'
            : '';
        generationDataLoading.value = false;

        if (activeYear.value) {
            daysOff.value = await request(`/academic-days-off/?academic_year_id=${activeYear.value.id}`);
            if (!calendarMonth.value) calendarMonth.value = activeYear.value.start_date.slice(0, 7);
        } else {
            daysOff.value = [];
        }
        const failed = [yearResult, ruleResult, curatorResult, subjectResult, groupResult, termResult].find(result => result.status === 'rejected');
        if (failed) error.value = failed.reason.message;
        const globalHours = curatorHours.value.filter(hour => !Number(hour.group_id));
        curatorCount.value = Math.min(2, Math.max(1, globalHours.length || 1));
        if (globalHours.length) {
            curatorForms.value = [0, 1].map(index => ({
                day_of_week: globalHours[index]?.day_of_week || 1,
                time_slot: globalHours[index]?.time_slot || 1,
                duration: globalHours[index]?.duration || 1,
                hour_type: globalHours[index]?.hour_type || 'curator',
            }));
        }
        if (courses.value.length && !courses.value.includes(form.value.course)) form.value.course = courses.value[0];
        if (!groups.value.some(group => group.id === form.value.group_id)) form.value.group_id = groups.value[0]?.id ?? null;
        if (!selectedGroup.value) calendarScope.value = 'all';
        await selectCalendarScope();
    };
    const toggleDayOff = async day => { if (!day || day.sunday || day.outside) return; notice.value = ''; const item = daysOff.value.find(value => value.day_date === day.value); if (!item && !confirm(`Точно сделать выходной на ${formatDate(day.value)}?`)) return; try { const response = await fetch(item ? `/academic-days-off/${item.id}` : '/academic-days-off/', item ? { method: 'DELETE' } : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ academic_year_id: activeYear.value.id, day_date: day.value, title: 'Общий выходной' }) }); if (!response.ok) throw new Error((await response.json()).detail); notice.value = item ? 'Дата снова доступна для расписания.' : `Дата стала общим выходным. Удалено занятий: ${response.headers.get('X-Removed-Schedule-Entries') || 0}.`; const result = await request(`/academic-days-off/?academic_year_id=${activeYear.value.id}`); daysOff.value = result; } catch (err) { error.value = err.message; } };
    const previousMonth = () => { const value = selectedMonth.value; calendarMonth.value = localDate(new Date(value.getFullYear(), value.getMonth() - 1, 1)).slice(0, 7); };
    const nextMonth = () => { const value = selectedMonth.value; calendarMonth.value = localDate(new Date(value.getFullYear(), value.getMonth() + 1, 1)).slice(0, 7); };
    const toggleGroupBreak = async day => {
        if (!day || day.outside) return;
        const item = groupBreaks.value.find(value => value.day_date === day.value);
        if (item && !breakRangeStart.value) {
            notice.value = '';
            try {
                const response = await fetch(`/group-break-days/${item.id}`, { method: 'DELETE' });
                if (!response.ok) throw new Error((await response.json()).detail || 'Операция не выполнена');
                notice.value = 'Дата снова доступна для этой группы.';
                await loadGroupBreaks();
            } catch (err) { error.value = err.message; }
            return;
        }
        if (!breakRangeStart.value) {
            breakRangeStart.value = day.value;
            notice.value = `Начало периода: ${formatDate(day.value)}. Теперь выберите последнюю дату.`;
            return;
        }
        const [start_date, end_date] = [breakRangeStart.value, day.value].sort();
        if (!confirm(`Сделать перерыв для группы ${selectedGroup.value?.number || ''} с ${formatDate(start_date)} по ${formatDate(end_date)}?`)) return;
        notice.value = '';
        try {
            const response = await fetch('/group-break-days/range/', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ academic_year_id: activeYear.value.id, group_id: selectedGroup.value.id, start_date, end_date, title: 'Перерыв группы' }) });
            if (!response.ok) throw new Error((await response.json()).detail || 'Операция не выполнена');
            notice.value = `Перерыв сохранён на ${response.headers.get('X-Added-Group-Break-Days') || 0} учебных дн. Удалено занятий группы: ${response.headers.get('X-Removed-Schedule-Entries') || 0}.`;
            breakRangeStart.value = '';
            await loadGroupBreaks();
        } catch (err) { error.value = err.message; }
    };
    const toggleCalendarDay = day => calendarScope.value === 'all' ? toggleDayOff(day) : toggleGroupBreak(day);
    const deleteGeneratedSchedule = async () => {
        if (!canDeleteSchedule.value || !generatedDeletePassword.value || generatedDeleteBusy.value) return;
        const scope = deleteScope.value;
        const password = generatedDeletePassword.value;
        const headers = { 'Content-Type': 'application/json' };
        generatedDeleteBusy.value = true;
        generatedDeleteError.value = '';
        generatedDeleteNotice.value = '';
        try {
            const preview = await request('/schedule/generated-delete/preview', {
                method: 'POST', headers, body: JSON.stringify(scope),
            });
            if (scope !== deleteScope.value) return;
            if (!preview.deletable) {
                generatedDeleteNotice.value = preview.protected
                    ? `Все найденные записи защищены. Количество: ${preview.protected}.`
                    : 'По выбранным условиям занятий нет.';
                return;
            }
            const protectedMessage = preview.protected ? `\nЗащищённых записей: ${preview.protected}.` : '';
            if (!confirm(`Удалить занятия по выбранным условиям? Количество: ${preview.deletable}.${protectedMessage}`)) return;
            const result = await request('/schedule/generated-delete', {
                method: 'POST', headers,
                body: JSON.stringify({ ...scope, password, preview_token: preview.preview_token }),
            });
            generatedDeleteNotice.value = `Удалено занятий: ${result.deleted}. Защищённых записей пропущено: ${result.skipped_archived + result.skipped_locked}.`;
        } catch (err) { generatedDeleteError.value = err.message; }
        finally {
            generatedDeletePassword.value = '';
            generatedDeleteBusy.value = false;
        }
    };
    const createRule = async () => { error.value = ''; const payload = { ...form.value, group_id: scope.value === 'group' ? form.value.group_id : null, course: scope.value === 'course' ? form.value.course : null }; try { await request('/algorithm-rules/', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }); await load(); } catch (err) { error.value = err.message; } };
    const removeRule = async rule => { if (!confirm(`Удалить правило для «${rule.subject_name}»?`)) return; try { await request(`/algorithm-rules/${rule.id}`, { method: 'DELETE' }); await load(); } catch (err) { error.value = err.message; } };
    const curatorBusy = ref(false);
    const createCuratorHours = async () => {
        if (curatorBusy.value) return;
        curatorBusy.value = true;
        curatorNotice.value = '';
        curatorError.value = '';
        try {
            await request('/curator-hours/common', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(curatorForms.value.slice(0, curatorCount.value).map(slot => ({
                    ...slot, hour_type: slot.hour_type || 'curator',
                }))),
            });
            await load();
            curatorNotice.value = `Сохранено общих часов: ${curatorCount.value}.`;
        } catch (err) {
            curatorError.value = err.message;
        } finally {
            curatorBusy.value = false;
        }
    };
    const scopeLabel = rule => rule.group_id ? `Группа ${groups.value.find(group => group.id === rule.group_id)?.number || rule.group_id}` : `${rule.course} курс`;
    const termLabel = rule => rule.term_number ? `${rule.term_number} семестр` : 'Все семестры';
    const modeLabel = mode => ({ auto: 'Авто (пары)', lessons: 'Только уроки', pairs: 'Только пары', pair_and_lesson: '1 пара + 1 урок' })[mode] || mode;
    onMounted(load);
    onMounted(loadGridSettings);
    return { ...generation, activeSettingsSection, settingsSections, activeYear, generationDataLoading, generationDataError, generationError,
        defaultGridSlots, maxGridSlots: MAX_GRID_SLOTS, gridSettingsBusy, gridSettingsLoaded, gridSettingsMessage, gridSettingsError, saveGridSettings,
        subjects, groups, rules, daysOff, curatorCount, curatorForms, curatorBusy, error, notice, curatorNotice, curatorError, scope, form, courses, termNumbers, calendarScope, calendarMonth, calendarTitle, calendarDays, groupBreaks, breakRangeStart, selectCalendarScope, toggleCalendarDay, formatDate, load, createRule, removeRule, createCuratorHours, previousMonth, nextMonth, scopeLabel, termLabel, modeLabel, generatedDeleteMode, generatedDeletePassword, generatedDeleteError, generatedDeleteNotice, generatedDeleteBusy, deleteYearId, deleteYear, years, deletePeriod, deleteStart, deleteEnd, deleteTermNumber, deleteTerms,
        deleteGroupMode, deleteGroupIds, deleteGroupSearch, deleteGroups, deleteYearLoading, canDeleteSchedule, deleteGeneratedSchedule };
} }).component('date-field', DateField).mount('#app');
