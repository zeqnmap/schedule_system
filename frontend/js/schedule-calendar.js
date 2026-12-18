function useScheduleCalendar({
    errorMessage, closeLesson,
}) {
    const { ref, computed, onMounted, watch } = Vue;

    const groups = ref([]);
    const teachers = ref([]);
    const rooms = ref([]);
    const plans = ref([]);
    const schedule = ref([]);
    const allSchedule = ref([]);
    const curatorHours = ref([]);
    const curatorOverrides = ref([]);
    const daysOff = ref([]);
    const groupBreakDays = ref([]);
    const terms = ref([]);
    const academicYears = ref([]);
    const selectedAcademicYearId = ref(Number(localStorage.getItem('elunavi-academic-year-id')) || null);
    const academicYearLoading = ref(true);
    const selectedGroupId = ref(null);
    const selectedTermId = ref(null);
    const selectedWeek = ref(1);
    const selectedDate = ref('');
    const isArchived = ref(false);
    const isArchivedAll = ref(false);
    let scheduleRequestId = 0;
    let archiveRequestId = 0;

    const currentGroup = computed(() => groups.value.find(gr => Number(gr.id) === Number(selectedGroupId.value)));
    const currentGroupNumber = computed(() => currentGroup.value?.number || '');
    const currentGroupWeeklyHours = computed(() => currentGroup.value?.weekly_hours || 30);
    const currentGroupSemesterWeeks = computed(() => currentGroup.value?.semester_weeks || 20);
    const currentGroupTerms = computed(() => terms.value
        .filter(term => Number(term.group_id) === Number(selectedGroupId.value))
        .sort((a, b) => Number(a.term_number || 0) - Number(b.term_number || 0)));
    const currentTerm = computed(() => currentGroupTerms.value.find(term => Number(term.id) === Number(selectedTermId.value)));
    const currentTermWeeks = computed(() => { const term = currentTerm.value; return term ? Array.from({ length: term.weeks }, (_, index) => term.start_week + index) : Array.from({ length: currentGroupSemesterWeeks.value }, (_, index) => index + 1); });
    const currentAcademicYear = computed(() => academicYears.value.find(year => Number(year.id) === Number(selectedAcademicYearId.value)));
    const localDate = value => `${value.getFullYear()}-${String(value.getMonth() + 1).padStart(2, '0')}-${String(value.getDate()).padStart(2, '0')}`;
    const weekForDate = value => {
        const year = currentAcademicYear.value;
        if (!year || !value) return 1;
        const start = new Date(`${year.start_date}T00:00:00`);
        const monday = new Date(start);
        monday.setDate(start.getDate() - ((start.getDay() + 6) % 7));
        return Math.max(1, Math.floor((new Date(`${value}T00:00:00`) - monday) / 604800000) + 1);
    };
    const dateForWeek = week => {
        const year = currentAcademicYear.value;
        if (!year) return '';
        const start = new Date(`${year.start_date}T00:00:00`), monday = new Date(start);
        monday.setDate(start.getDate() - ((start.getDay() + 6) % 7) + (Number(week) - 1) * 7);
        return localDate(monday);
    };
    const calendarDateForDay = day => {
        const year = currentAcademicYear.value;
        if (!year) return null;
        const start = new Date(`${year.start_date}T00:00:00`);
        const monday = new Date(start);
        monday.setDate(start.getDate() - ((start.getDay() + 6) % 7) + (Number(selectedWeek.value) - 1) * 7 + day - 1);
        return monday;
    };
    const formatDayDate = day => {
        const value = calendarDateForDay(day);
        return value ? value.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' }) : '';
    };
    const isBeforeTermStart = day => {
        const value = calendarDateForDay(day), term = currentTerm.value;
        return Boolean(value && term && value < new Date(`${term.start_date}T00:00:00`));
    };
    const currentWeekActualHours = computed(() => schedule.value.length);
    const currentGroupHasSaturday = computed(() => Boolean(currentGroup.value?.has_saturday));
    const showSaturday = computed(() => currentGroupHasSaturday.value || schedule.value.some(e => e.day_of_week === 6));

    const loadCuratorOverrides = async () => { if (!selectedGroupId.value) { curatorOverrides.value = []; return; } const response = await fetch(`/group-curator-hour-overrides/?group_id=${selectedGroupId.value}`); curatorOverrides.value = response.ok ? await response.json() : []; };
    const loadCalendarBlocks = async () => {
        const yearId = selectedAcademicYearId.value, groupId = selectedGroupId.value;
        if (!yearId || !groupId) { daysOff.value = []; groupBreakDays.value = []; return; }
        const [daysResponse, breaksResponse] = await Promise.all([
            fetch(`/academic-days-off/?academic_year_id=${yearId}`),
            fetch(`/group-break-days/?group_id=${groupId}&academic_year_id=${yearId}`),
        ]);
        const [yearDaysOff, groupDaysOff] = await Promise.all([
            daysResponse.ok ? daysResponse.json() : [], breaksResponse.ok ? breaksResponse.json() : [],
        ]);
        if (yearId !== selectedAcademicYearId.value || groupId !== selectedGroupId.value) return;
        daysOff.value = yearDaysOff;
        groupBreakDays.value = groupDaysOff;
    };
    const fetchYearData = async (yearId) => {
        const yearParam = yearId ? `?academic_year_id=${yearId}` : '';
        const [plansResponse, termsResponse] = await Promise.all([
            fetch(`/course_plans/${yearParam}`), fetch(`/group-terms/${yearParam}`),
        ]);
        if (!plansResponse.ok || !termsResponse.ok) throw new Error('Не удалось загрузить учебный год.');
        return Promise.all([plansResponse.json(), termsResponse.json()]);
    };
    const fetchData = async () => {
        const yearResponse = await fetch('/academic-years/');
        if (!yearResponse.ok) throw new Error('Не удалось загрузить список учебных годов.');
        academicYears.value = await yearResponse.json();
        if (!currentAcademicYear.value) {
            selectedAcademicYearId.value = academicYears.value.find(year => year.is_active)?.id || academicYears.value[0]?.id || null;
        }
        const [gRes, tRes, rRes, cRes, [yearPlans, yearTerms]] = await Promise.all([
            fetch('/groups/'), fetch('/teachers/'), fetch('/rooms/'), fetch('/curator-hours/'),
            fetchYearData(selectedAcademicYearId.value),
        ]);
        if (gRes.ok) {
            groups.value = await gRes.json();
            if (groups.value.length && !selectedGroupId.value) selectedGroupId.value = groups.value[0].id;
        }
        if (tRes.ok) teachers.value = await tRes.json();
        if (rRes.ok) rooms.value = await rRes.json();
        if (cRes.ok) curatorHours.value = await cRes.json();
        plans.value = yearPlans;
        terms.value = yearTerms;
        selectedTermId.value = currentGroupTerms.value[0]?.id || null;
        await Promise.all([loadCuratorOverrides(), loadCalendarBlocks()]);
    };
    const selectAcademicYear = async event => {
        const select = event.currentTarget;
        const yearId = Number(select.value);
        if (academicYearLoading.value || yearId === Number(selectedAcademicYearId.value)
            || !academicYears.value.some(year => Number(year.id) === yearId)) return;

        academicYearLoading.value = true;
        errorMessage.value = '';
        try {
            const [yearPlans, yearTerms] = await fetchYearData(yearId);
            selectedAcademicYearId.value = yearId;
            localStorage.setItem('elunavi-academic-year-id', String(yearId));
            plans.value = yearPlans;
            terms.value = yearTerms;
            const term = currentGroupTerms.value[0];
            selectedTermId.value = term?.id || null;
            selectedWeek.value = term?.start_week || 1;
            selectedDate.value = term?.start_date || '';
            closeLesson();
            schedule.value = [];
            allSchedule.value = [];
            daysOff.value = [];
            groupBreakDays.value = [];
            isArchived.value = false;
            isArchivedAll.value = false;
            await Promise.all([loadCalendarBlocks(), fetchSchedule(), fetchArchiveStatus()]);
        } catch (error) {
            select.value = String(selectedAcademicYearId.value || '');
            errorMessage.value = error.message || 'Не удалось загрузить учебный год.';
        } finally {
            academicYearLoading.value = false;
        }
    };
    const fetchSchedule = async ({ requireSuccess = false } = {}) => {
        const groupId = Number(selectedGroupId.value), termId = Number(selectedTermId.value), week = Number(selectedWeek.value);
        const yearId = selectedAcademicYearId.value;
        const requestId = ++scheduleRequestId;
        if (!groupId || !termId) { schedule.value = []; allSchedule.value = []; return; }
        const [res, allRes] = await Promise.all([
            fetch(`/schedule/?group_id=${groupId}&week_number=${week}&term_id=${termId}`),
            fetch(`/schedule/?week_number=${week}&academic_year_id=${yearId || ''}`),
        ]);
        if (requireSuccess && (!res.ok || !allRes.ok)) throw new Error('Не удалось обновить расписание');
        const [termSchedule, weekSchedule] = await Promise.all([
            res.ok ? res.json() : [],
            allRes.ok ? allRes.json() : [],
        ]);
        // Пользователь мог уже выбрать другой семестр или дату, пока шёл запрос.
        if (requestId !== scheduleRequestId || yearId !== selectedAcademicYearId.value || groupId !== Number(selectedGroupId.value) || termId !== Number(selectedTermId.value) || week !== Number(selectedWeek.value)) return;
        schedule.value = termSchedule;
        allSchedule.value = weekSchedule;
    };
    const fetchArchiveStatus = async () => {
        const groupId = Number(selectedGroupId.value), week = Number(selectedWeek.value);
        const yearId = selectedAcademicYearId.value;
        const requestId = ++archiveRequestId;
        if (!groupId || !yearId) { isArchived.value = false; isArchivedAll.value = false; return; }
        const [res, allRes] = await Promise.all([
            fetch(`/archived-weeks/status?group_id=${groupId}&week_number=${week}&academic_year_id=${yearId}`),
            fetch(`/archived-weeks/status-all?week_number=${week}&academic_year_id=${yearId}`),
        ]);
        const [groupStatus, allStatus] = await Promise.all([
            res.ok ? res.json() : null,
            allRes.ok ? allRes.json() : null,
        ]);
        if (requestId !== archiveRequestId || yearId !== selectedAcademicYearId.value || groupId !== Number(selectedGroupId.value) || week !== Number(selectedWeek.value)) return;
        isArchived.value = Boolean(groupStatus?.is_archived);
        isArchivedAll.value = Boolean(allStatus?.is_archived);
    };
    const changeWeeklyHoursPrompt = async () => {
        const input = prompt(`Введите норму уроков в неделю для группы ${currentGroupNumber.value} (1–72):`, currentGroupWeeklyHours.value);
        if (input === null) return;
        const parsed = Number(input);
        if (!Number.isInteger(parsed) || parsed < 1 || parsed > 72) { errorMessage.value = 'Укажите целое число от 1 до 72.'; return; }
        const res = await fetch(`/groups/${selectedGroupId.value}/set-weekly-hours`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ weekly_hours: parsed }) });
        if (res.ok) currentGroup.value.weekly_hours = (await res.json()).weekly_hours;
    };
    const toggleArchive = async () => { const res = await fetch('/archived-weeks/toggle', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ group_id: selectedGroupId.value, week_number: selectedWeek.value, academic_year_id: selectedAcademicYearId.value }) }); if (res.ok) { isArchived.value = (await res.json()).is_archived; await fetchArchiveStatus(); } };
    const toggleArchiveAll = async () => { const res = await fetch('/archived-weeks/toggle-all', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ week_number: selectedWeek.value, academic_year_id: selectedAcademicYearId.value }) }); if (res.ok) { const data = await res.json(); isArchivedAll.value = data.is_archived; await fetchArchiveStatus(); } };
    const selectTerm = termId => {
        const term = currentGroupTerms.value.find(item => Number(item.id) === Number(termId));
        if (!term) return;
        selectedTermId.value = term.id;
        selectedWeek.value = Number(term.start_week || 1);
        selectedDate.value = term.start_date;
        closeLesson();
        errorMessage.value = '';
    };
    watch(selectedGroupId, async () => {
        const termForSelectedDate = currentGroupTerms.value.find(term => selectedDate.value && selectedDate.value >= term.start_date && selectedDate.value <= term.end_date);
        selectedTermId.value = termForSelectedDate?.id || currentGroupTerms.value[0]?.id || null;
        await Promise.all([loadCuratorOverrides(), loadCalendarBlocks()]);
    });
    watch(selectedTermId, () => {
        const term = currentTerm.value;
        const dateIsInTerm = Boolean(term && selectedDate.value && selectedDate.value >= term.start_date && selectedDate.value <= term.end_date);
        if (currentTermWeeks.value.length) {
            selectedWeek.value = dateIsInTerm ? weekForDate(selectedDate.value) : currentTermWeeks.value[0];
            if (!dateIsInTerm) selectedDate.value = term?.start_date || dateForWeek(selectedWeek.value);
        }
        fetchSchedule();
        fetchArchiveStatus();
    });
    watch(selectedDate, value => { if (!value) return; const week = weekForDate(value); if (currentTermWeeks.value.includes(week)) selectedWeek.value = week; });
    watch(selectedWeek, () => { fetchSchedule(); fetchArchiveStatus(); });
    onMounted(async () => {
        try {
            await fetchData();
            await Promise.all([fetchSchedule(), fetchArchiveStatus()]);
        } catch (error) {
            errorMessage.value = error.message || 'Не удалось загрузить расписание.';
        } finally {
            academicYearLoading.value = false;
        }
    });
    const getDayName = dayNum => ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота'][dayNum - 1];
    const getTeacherName = id => teachers.value.find(t => t.id === id)?.name || `Преп. ${id}`;
    const getTeacherNames = entry => [entry.teacher_id, entry.teacher2_id].filter(Boolean).map(getTeacherName).join(' / ');
    const getRoomNames = entry => [...new Set([entry.room_name, entry.room2_name].filter(Boolean))].join(' / ') || '—';
    const getEntries = (day, slot) => schedule.value.filter(e => e.day_of_week === day && e.time_slot === slot);
    const hasActiveEntry = (day, slot) => getEntries(day, slot).length > 0;

    return {
        groups, teachers, rooms, plans, schedule, allSchedule, curatorHours, curatorOverrides,
        daysOff, groupBreakDays, terms, academicYears, selectedAcademicYearId, academicYearLoading,
        selectAcademicYear, selectedGroupId, selectedTermId, selectedWeek, selectedDate, isArchived,
        isArchivedAll, currentGroup, currentAcademicYear, currentGroupTerms, currentTermWeeks,
        currentTerm, selectTerm, getDayName, getTeacherName, getTeacherNames, getRoomNames,
        getEntries, hasActiveEntry, currentGroupNumber, currentGroupWeeklyHours,
        currentWeekActualHours, currentGroupSemesterWeeks, showSaturday, changeWeeklyHoursPrompt,
        toggleArchive, toggleArchiveAll, formatDayDate, isBeforeTermStart, localDate,
        calendarDateForDay, weekForDate, fetchSchedule, loadCuratorOverrides,
    };
}
