const { createApp, ref, computed, onMounted, watch, nextTick } = Vue;
createApp({ render: window.elunaviRenders["index.html"], setup() {
    const groups = ref([]), teachers = ref([]), rooms = ref([]), plans = ref([]), schedule = ref([]), allSchedule = ref([]), curatorHours = ref([]), curatorOverrides = ref([]), daysOff = ref([]), groupBreakDays = ref([]), terms = ref([]), academicYears = ref([]);
    const selectedAcademicYearId = ref(Number(localStorage.getItem('elunavi-academic-year-id')) || null);
    const academicYearLoading = ref(true);
    const selectedGroupId = ref(null), selectedTermId = ref(null), selectedWeek = ref(1), selectedDate = ref(''), isArchived = ref(false), isArchivedAll = ref(false), isGenerating = ref(false);
    const generationProgress = ref(0), generationCompleted = ref(0), generationTotal = ref(0), generationNotice = ref(null), generationPreflight = ref(null), preflightLoading = ref(false);
    const generationJobId = ref(null), cancellationPending = ref(false), cancellationError = ref('');
    watch(isGenerating, active => document.body.classList.toggle('generation-active', active));
    const modalMode = ref(null), form = ref({}), selectedPlanId = ref(null), activeCardId = ref(null), curatorEdit = ref(null), generationScope = ref(null), generationSettings = ref([]), scheduleAction = ref(null), errorMessage = ref('');
    watch(() => Boolean(generationScope.value || isGenerating.value), locked => {
        document.documentElement.classList.toggle('generation-scroll-locked', locked);
    });
    watch(generationScope, async (scope, previous) => {
        await nextTick();
        if (scope && !previous) document.getElementById('generation-dialog-title')?.focus();
        if (!scope) document.getElementById('open-generation-dialog')?.focus();
    });
    const slotOptions = ref({ plans: [], teachers: [], rooms: [] }), slotOptionsLoading = ref(false);
    const lessonError = ref('');
    let slotOptionsRequestId = 0;
    let scheduleRequestId = 0;
    let archiveRequestId = 0;
    let generationPreflightRequestId = 0;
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
    const isOverlapPlan = plan => Boolean(slotOptions.value.overlap_plans?.[plan.id]?.length);
    const groupPlans = computed(() => plans.value.filter(plan =>
        Number(plan.group_id) === Number(form.value.group_id) && Number(plan.term_id) === Number(form.value.term_id)
        && (slotOptions.value.plans.includes(plan.id) || isOverlapPlan(plan))
    ));
    const selectedPlan = computed(() => groupPlans.value.find(plan => plan.id === selectedPlanId.value) || null);
    const overlapTeacherIds = computed(() => slotOptions.value.overlap_plans?.[selectedPlanId.value] || []);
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
            modalMode.value = null;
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
    const fetchSchedule = async () => {
        const groupId = Number(selectedGroupId.value), termId = Number(selectedTermId.value), week = Number(selectedWeek.value);
        const yearId = selectedAcademicYearId.value;
        const requestId = ++scheduleRequestId;
        if (!groupId || !termId) { schedule.value = []; allSchedule.value = []; return; }
        const [res, allRes] = await Promise.all([
            fetch(`/schedule/?group_id=${groupId}&week_number=${week}&term_id=${termId}`),
            fetch(`/schedule/?week_number=${week}&academic_year_id=${yearId || ''}`),
        ]);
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
        modalMode.value = null;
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
    const curatorHourForDate = (day, slot) => {
        const hour = curatorHours.value.filter(item => item.day_of_week === day && slot >= item.time_slot && slot < item.time_slot + item.duration)[0];
        if (!hour) return null;
        const scheduleDate = localDate(calendarDateForDay(day));
        if (daysOff.value.some(item => item.day_date === scheduleDate) || groupBreakDays.value.some(item => item.day_date === scheduleDate)) return null;
        const override = curatorOverrides.value.find(item => Number(item.curator_hour_id) === Number(hour.id) && item.schedule_date === scheduleDate);
        return {
            ...hour,
            source_id: hour.id,
            schedule_date: scheduleDate,
            is_hidden: Boolean(override?.is_hidden),
            teacher_id: override?.teacher_id ?? hour.teacher_id ?? currentGroup.value?.curator_teacher_id ?? null,
            room_name: override?.room_name ?? hour.room_name ?? currentGroup.value?.curator_room_name ?? '',
        };
    };
    const curatorHourAt = (day, slot) => { const hour = curatorHourForDate(day, slot); return hour?.is_hidden ? null : hour; };
    const hiddenCuratorHourAt = (day, slot) => { const hour = curatorHourForDate(day, slot); return hour?.is_hidden ? hour : null; };
    const curatorTeacherName = hour => hour?.teacher_id ? getTeacherName(hour.teacher_id) : 'Куратор не указан';
    const curatorRoomName = hour => hour?.room_name || '—';
    const curatorCardId = hour => `curator-${hour.source_id}-${hour.schedule_date}`;
    const openCuratorEdit = hour => { if (isArchived.value) return; curatorEdit.value = { curator_hour_id: hour.source_id, schedule_date: hour.schedule_date, hour_type: hour.hour_type, teacher_id: hour.teacher_id || null, room_name: hour.room_name || '' }; activeCardId.value = null; };
    const saveCuratorEdit = async () => {
        if (!curatorEdit.value) return;
        const response = await fetch(`/group-curator-hour-overrides/${selectedGroupId.value}/${curatorEdit.value.curator_hour_id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ schedule_date: curatorEdit.value.schedule_date, teacher_id: curatorEdit.value.teacher_id || null, room_name: curatorEdit.value.room_name || null, is_hidden: false }) });
        if (!response.ok) { const data = await response.json().catch(() => ({})); errorMessage.value = data.detail || 'Не удалось сохранить изменения'; return; }
        curatorEdit.value = null; await loadCuratorOverrides();
    };
    const removeCuratorHourFromGroup = async hour => {
        if (!confirm(`Удалить «${hour.hour_type === 'information' ? 'Информационный' : 'Кураторский'} час» только из расписания группы ${currentGroupNumber.value}?`)) return;
        const response = await fetch(`/group-curator-hour-overrides/${selectedGroupId.value}/${hour.source_id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ schedule_date: hour.schedule_date, is_hidden: true }) });
        if (!response.ok) { const data = await response.json().catch(() => ({})); errorMessage.value = data.detail || 'Не удалось удалить час'; return; }
        activeCardId.value = null; await loadCuratorOverrides();
    };
    const removeCuratorHourForAllGroups = async hour => {
        const title = hour.hour_type === 'information' ? 'Информационный' : 'Кураторский';
        if (!confirm(`Удалить «${title} час» ${hour.schedule_date} у всех групп? Это не затронет другие даты.`)) return;
        const response = await fetch(`/curator-hours/${hour.source_id}/hide-for-all?schedule_date=${encodeURIComponent(hour.schedule_date)}&academic_year_id=${selectedAcademicYearId.value}`, { method: 'POST' });
        if (!response.ok) { const data = await response.json().catch(() => ({})); errorMessage.value = data.detail || 'Не удалось удалить час у всех групп'; return; }
        activeCardId.value = null; await loadCuratorOverrides();
    };
    const restoreCuratorHourForGroup = async hour => {
        const response = await fetch(`/group-curator-hour-overrides/${selectedGroupId.value}/${hour.source_id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ schedule_date: hour.schedule_date, is_hidden: false }) });
        if (!response.ok) { const data = await response.json().catch(() => ({})); errorMessage.value = data.detail || 'Не удалось вернуть час'; return; }
        await loadCuratorOverrides();
    };
    const updateRoomFromTeacher = () => { const teacher = teachers.value.find(t => Number(t.id) === Number(form.value.teacher_id)); if (teacher && availableRooms.value.some(room => room.name === teacher.room_name)) form.value.room_name = teacher.room_name; else if (!availableRooms.value.some(room => room.name === form.value.room_name)) form.value.room_name = availableRooms.value[0]?.name || ''; if (form.value.room2_name === form.value.room_name) form.value.room2_name = null; };
    const sameSlotEntries = computed(() => allSchedule.value.filter(entry => entry.day_of_week === Number(form.value.day_of_week) && entry.time_slot === Number(form.value.time_slot) && entry.id !== form.value.id));
    const availableTimeSlots = computed(() => {
        const day = Number(form.value.day_of_week);
        if (!day) return [];
        return Array.from({ length: 12 }, (_, index) => index + 1).filter(slot => {
            if (modalMode.value === 'edit' && Number(form.value.time_slot) === slot) return true;
            return !hasActiveEntry(day, slot) && !curatorHourAt(day, slot);
        });
    });
    const roomBusy = roomName => {
        const room = rooms.value.find(item => item.name === roomName);
        const capacity = Math.max(1, Number(room?.max_simultaneous_groups) || 1);
        return sameSlotEntries.value.filter(entry => [entry.room_name, entry.room2_name].includes(roomName)).length >= capacity;
    };
    const availableTeachers = computed(() => teachers.value.filter(teacher =>
        slotOptions.value.teachers.includes(teacher.id) || overlapTeacherIds.value.includes(teacher.id)
    ));
    const availableTeachers2 = computed(() => availableTeachers.value.filter(teacher => teacher.id !== Number(form.value.teacher_id)));
    const availableRooms = computed(() => [...rooms.value, { name: 'Без кабинета' }].filter(room => slotOptions.value.rooms.includes(room.name) && (room.name === 'Без кабинета' || !roomBusy(room.name))).sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true })));
    const availableRooms2 = computed(() => availableRooms.value.filter(room => room.name !== form.value.room_name && room.name !== 'Без кабинета'));
    const loadSlotOptions = async (keepOverlapSelection = false) => {
        const requestId = ++slotOptionsRequestId;
        slotOptions.value = { plans: [], teachers: [], rooms: [] };
        slotOptionsLoading.value = false;
        lessonError.value = '';
        if (!modalMode.value || !form.value.group_id || !form.value.term_id || !form.value.day_of_week || !form.value.time_slot) return;
        slotOptionsLoading.value = true;
        const params = new URLSearchParams({ group_id: form.value.group_id, term_id: form.value.term_id, week_number: form.value.week_number, day_of_week: form.value.day_of_week, time_slot: form.value.time_slot });
        if (modalMode.value === 'edit') params.set('exclude_entry_id', form.value.id);
        try {
            const response = await fetch(`/schedule/available-options?${params}`);
            if (!response.ok) throw new Error('Не удалось проверить доступность ресурсов');
            const options = await response.json();
            if (requestId !== slotOptionsRequestId) return;
            slotOptions.value = options;
            if (!selectedPlan.value || (!keepOverlapSelection && isOverlapPlan(selectedPlan.value))) {
                selectedPlanId.value = null;
                form.value.subject_name = '';
            }
            if (!availableTeachers.value.some(teacher => Number(teacher.id) === Number(form.value.teacher_id))) form.value.teacher_id = null;
            if (!availableTeachers2.value.some(teacher => Number(teacher.id) === Number(form.value.teacher2_id))) form.value.teacher2_id = null;
            if (!availableRooms.value.some(room => room.name === form.value.room_name)) form.value.room_name = '';
            if (!availableRooms2.value.some(room => room.name === form.value.room2_name)) form.value.room2_name = null;
        } catch (error) {
            if (requestId === slotOptionsRequestId) lessonError.value = error.message;
        } finally {
            if (requestId === slotOptionsRequestId) slotOptionsLoading.value = false;
        }
    };
    watch(() => [modalMode.value, form.value.id, form.value.day_of_week, form.value.time_slot], ([mode, id], [previousMode, previousId]) => {
        if (mode === 'create' && form.value.time_slot !== null && !availableTimeSlots.value.includes(Number(form.value.time_slot))) {
            form.value.time_slot = availableTimeSlots.value[0] || null;
        }
        loadSlotOptions(mode === 'edit' && (previousMode !== mode || previousId !== id));
    });
    watch(() => form.value.room_name, () => { if (form.value.room2_name === form.value.room_name) form.value.room2_name = null; });
    const onPlanChange = () => {
        const plan = selectedPlan.value;
        if (!plan) return;
        form.value.subject_name = plan.subject_name;
        form.value.teacher_id = availableTeachers.value.some(teacher => teacher.id === plan.teacher_id) ? plan.teacher_id : null;
        form.value.teacher2_id = availableTeachers2.value.some(teacher => teacher.id === plan.teacher2_id) ? plan.teacher2_id : null;
        if (plan.requires_room === false) {
            form.value.room_name = 'Без кабинета';
            form.value.room2_name = null;
            return;
        }
        form.value.room_name = availableRooms.value.some(room => room.name === plan.room_name) ? plan.room_name : '';
        form.value.room2_name = availableRooms2.value.some(room => room.name === plan.room2_name) ? plan.room2_name : null;
        if (!form.value.room_name && !isOverlapPlan(plan)) updateRoomFromTeacher();
    };
    const openEditModal = entry => {
        if (isArchived.value) return;
        modalMode.value = 'edit';
        form.value = { ...entry };
        selectedPlanId.value = entry.plan_id ?? null;
    };
    const toggleCardActions = entryId => { if (!isArchived.value) activeCardId.value = activeCardId.value === entryId ? null : entryId; };
    const openCreateModal = (day, slot) => { if (isArchived.value || curatorHourAt(day, slot) || hasActiveEntry(day, slot)) return; modalMode.value = 'create'; selectedPlanId.value = null; form.value = { week_number: selectedWeek.value, term_id: selectedTermId.value, day_of_week: day, time_slot: slot, teacher_id: null, teacher2_id: null, group_id: Number(selectedGroupId.value), subject_name: '', room_name: '', room2_name: null }; };
    const saveEntry = async () => {
        if (slotOptionsLoading.value || !selectedPlan.value
            || !availableTeachers.value.some(teacher => teacher.id === form.value.teacher_id)
            || !availableRooms.value.some(room => room.name === form.value.room_name)) {
            lessonError.value = 'Выберите доступные предмет, преподавателя и кабинет';
            return;
        }
        const editing = modalMode.value === 'edit';
        const url = editing ? `/schedule/${form.value.id}` : '/schedule/';
        const payload = { ...form.value, schedule_date: null, plan_id: selectedPlanId.value };
        if ([payload.teacher_id, payload.teacher2_id].some(id => overlapTeacherIds.value.includes(id))) {
            payload.overlap_plan_id = selectedPlanId.value;
        }
        const response = await fetch(url, {
            method: editing ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            lessonError.value = data.detail || 'Не удалось сохранить занятие';
            return;
        }
        await fetchSchedule();
        modalMode.value = null;
    };
    const deleteEntry = async () => { if (!confirm('ВНИМАНИЕ! Это полностью сотрет урок из базы. Продолжить?')) return; await fetch(`/schedule/${form.value.id}`, { method: 'DELETE' }); await fetchSchedule(); modalMode.value = null; };
    const deleteCardEntry = async entry => { if (!confirm('Удалить занятие без возможности восстановления?')) return; const response = await fetch(`/schedule/${entry.id}`, { method: 'DELETE' }); if (response.ok) { activeCardId.value = null; await fetchSchedule(); } };
    const generationTerms = computed(() => [...new Set(terms.value.filter(term => !term.is_locked).map(term => term.term_number))].sort((a, b) => a - b));
    const generationDates = ref({ start: '', end: '' });
    const generationGroupMode = ref('all');
    const generationGroupIds = ref([]);
    const generationGroupSearch = ref('');
    const matchingGenerationGroups = computed(() => generationSettings.value.filter(group =>
        String(group.number).includes(generationGroupSearch.value.trim())
    ));
    const scopedGenerationSettings = computed(() => generationGroupMode.value === 'all'
        ? generationSettings.value
        : generationSettings.value.filter(group => generationGroupIds.value.includes(group.group_id))
    );
    const eligibleGenerationSettings = computed(() => {
        const eligible = generationPreflight.value?.eligible_group_ids;
        return Array.isArray(eligible)
            ? scopedGenerationSettings.value.filter(group => eligible.includes(group.group_id))
            : scopedGenerationSettings.value;
    });
    const generationGroupLabel = computed(() => {
        if (generationGroupMode.value === 'all') return 'Все группы';
        const numbers = scopedGenerationSettings.value.map(group => group.number);
        if (numbers.length === 1) return `Группа ${numbers[0]}`;
        if (numbers.length <= 4) return numbers.length ? `Группы ${numbers.join(', ')}` : 'Выберите группы';
        return `Выбрано групп: ${numbers.length}`;
    });
    const generationLabel = scope => {
        if (scope === 'range') return 'По датам';
        return scope === 'all' ? 'Все открытые семестры' : `Семестр ${scope}`;
    };
    const generationQuery = scope => {
        const params = new URLSearchParams();
        if (scope !== 'all' && scope !== 'range') params.set('term_number', scope);
        if (selectedAcademicYearId.value) params.set('academic_year_id', selectedAcademicYearId.value);
        if (scope === 'range') {
            params.set('start_date', generationDates.value.start);
            params.set('end_date', generationDates.value.end);
        }
        if (generationGroupMode.value === 'selected') {
            for (const groupId of generationGroupIds.value) params.append('group_ids', groupId);
        }
        return params.size ? `?${params}` : '';
    };
    const openGenerationDialog = () => {
        const eligibleGroups = new Set(terms.value.filter(term => !term.is_locked && term.is_active !== false).map(term => term.group_id));
        generationSettings.value = groups.value
            .filter(group => eligibleGroups.has(group.id))
            .map(group => ({ group_id: group.id, number: group.number, weekly_hours: group.weekly_hours ?? 30, has_saturday: Boolean(group.has_saturday) }))
            .sort((a, b) => Number(a.number) - Number(b.number));
        errorMessage.value = '';
        generationNotice.value = null;
        generationDates.value = { start: '', end: '' };
        generationGroupMode.value = 'all';
        generationGroupIds.value = [];
        generationGroupSearch.value = '';
        generationScope.value = 'all';
        loadGenerationPreflight();
    };
    const loadGenerationPreflight = async () => {
        const requestId = ++generationPreflightRequestId;
        const scope = generationScope.value;
        const isCurrent = () => requestId === generationPreflightRequestId && generationScope.value === scope;
        generationPreflight.value = null;
        errorMessage.value = '';
        if (scope === 'range') {
            const { start, end } = generationDates.value;
            if (!start || !end || start > end) {
                preflightLoading.value = false;
                if (start && end) errorMessage.value = 'Дата «По» должна быть не раньше даты «С».';
                return;
            }
        }
        if (generationGroupMode.value === 'selected' && !generationGroupIds.value.length) {
            preflightLoading.value = false;
            return;
        }
        preflightLoading.value = true;
        const query = generationQuery(scope);
        try {
            const response = await fetch(`/generate_schedule/preflight${query}`);
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.detail || 'Не удалось проверить данные');
            if (isCurrent()) generationPreflight.value = data;
        } catch (error) {
            if (isCurrent()) errorMessage.value = error.message || 'Не удалось проверить данные';
        } finally {
            if (isCurrent()) preflightLoading.value = false;
        }
    };
    const selectGenerationScope = scope => { generationScope.value = scope; loadGenerationPreflight(); };
    const setGenerationDate = (field, value) => {
        generationDates.value[field] = value;
        loadGenerationPreflight();
    };
    const setGenerationGroupMode = mode => {
        generationGroupMode.value = mode;
        loadGenerationPreflight();
    };
    const toggleGenerationGroup = (groupId, selected) => {
        generationGroupIds.value = selected
            ? [...generationGroupIds.value, groupId]
            : generationGroupIds.value.filter(id => id !== groupId);
        loadGenerationPreflight();
    };
    const parseGenerationResult = message => {
        const [summary, details = ''] = String(message || '').split(/\n\nНЕДОСТАВЛЕННЫЕ ЧАСЫ[^:]*:\n/);
        const shortages = details.split('\n').map(item => item.trim()).filter(Boolean).map(item => {
            const match = item.match(/^Гр\.\s*(.+?),\s*(.+?):\s*не доставлено\s+(\d+)\s*ч\.?$/i);
            return match ? { group: match[1], subject: match[2], hours: Number(match[3]) } : { group: '', subject: item, hours: null };
        });
        return { summary: summary.trim(), shortages };
    };
    const cancelGeneration = async () => {
        if (!generationJobId.value || cancellationPending.value) return;
        const id = generationJobId.value;
        cancellationPending.value = true;
        cancellationError.value = '';
        try {
            const response = await fetch(`/generation-jobs/${id}/cancel`, { method: 'POST' });
            if (!response.ok) {
                const data = await response.json().catch(() => ({}));
                throw new Error(data.detail || 'Не удалось отменить расчёт.');
            }
        } catch (error) {
            if (generationJobId.value === id) {
                cancellationError.value = error.message || 'Не удалось отменить расчёт.';
                cancellationPending.value = false;
            }
        }
    };
    const generateScheduleAll = async (force = false) => {
        if (preflightLoading.value || isGenerating.value || !(force ? generationPreflight.value?.can_force : generationPreflight.value?.ready)) return;
        const scope = generationScope.value || 'all';
        const byDate = scope === 'range';
        if (!byDate && eligibleGenerationSettings.value.some(group => !Number.isInteger(Number(group.weekly_hours)) || Number(group.weekly_hours) < 1 || Number(group.weekly_hours) > 72)) {
            errorMessage.value = 'Норма каждой группы должна быть от 1 до 72 часов.';
            return;
        }
        const dates = generationDates.value;
        const formatDate = value => value.split('-').reverse().join('.');
        const confirmation = byDate
            ? `Сгенерировать расписание с ${formatDate(dates.start)} по ${formatDate(dates.end)} включительно? Будут заменены автоматически созданные занятия на открытых датах диапазона.`
            : `Сгенерировать расписание: ${generationLabel(scope)}?\nИзменения затронут только выбранные открытые семестры.`;
        const warning = force ? '\nСеместры и предметы с проблемами будут пропущены. Их занятия сохранятся.' : '';
        if (!confirm(`${confirmation}\n${generationGroupLabel.value}.${warning}`)) return;
        isGenerating.value = true; errorMessage.value = '';
        generationProgress.value = 0; generationCompleted.value = 0; generationTotal.value = 0;
        generationJobId.value = null; cancellationPending.value = false; cancellationError.value = '';
        const query = generationQuery(scope);
        const forceQuery = force ? `${query ? '&' : '?'}force=true` : '';
        const options = { method: 'POST' };
        if (!byDate) {
            options.headers = { 'Content-Type': 'application/json' };
            options.body = JSON.stringify(eligibleGenerationSettings.value.map(group => ({
                group_id: group.group_id, weekly_hours: Number(group.weekly_hours), has_saturday: group.has_saturday,
            })));
        }
        try {
            const res = await fetch(`/generate_schedule/stream${query}${forceQuery}`, options);
            if (!res.ok) {
                const failure = await res.json().catch(() => ({}));
                throw new Error(failure.detail || 'Не удалось запустить генерацию');
            }
            if (!res.body) throw new Error('Браузер не поддерживает получение прогресса');
            const reader = res.body.getReader(), decoder = new TextDecoder();
            let buffer = '', result = null;
            const handleLine = line => {
                if (!line.trim()) return;
                const update = JSON.parse(line);
                if (update.type === 'job') generationJobId.value = update.job_id;
                else if (update.type === 'progress') {
                    generationCompleted.value = update.completed;
                    generationTotal.value = update.total;
                    generationProgress.value = update.total ? Math.min(99, Math.round(update.completed / update.total * 100)) : 0;
                } else if (update.type === 'result') result = update;
            };
            while (true) {
                const { value, done } = await reader.read();
                buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
                const lines = buffer.split('\n');
                buffer = lines.pop();
                lines.forEach(handleLine);
                if (done) break;
            }
            if (buffer) handleLine(buffer);
            if (!result) throw new Error('Соединение прервалось до завершения генерации');
            if (result.cancelled) {
                generationScope.value = null;
                generationNotice.value = { ...parseGenerationResult(result.message), cancelled: true };
                return;
            }
            if (!result.ok) throw new Error(result.message);
            generationProgress.value = 100;
            generationScope.value = null;
            generationNotice.value = { ...parseGenerationResult(result.message), byDate, partial: force };
            const groupsResponse = byDate ? null : await fetch('/groups/');
            if (groupsResponse?.ok) groups.value = await groupsResponse.json();
            await fetchSchedule();
        } catch (e) { errorMessage.value = e.message || 'Ошибка связи с сервером.'; }
        finally {
            isGenerating.value = false;
            generationJobId.value = null;
            cancellationPending.value = false;
        }
    };
    const scheduleAudiences = [
        { value: 'student', label: 'Учащиеся' },
        { value: 'teacher', label: 'Преподаватели' },
    ];
    const schedulePeriods = [
        { value: 'day', label: 'Этот день' },
        { value: 'week', label: 'Вся неделя' },
        { value: 'range', label: 'Диапазон дат' },
    ];
    let scheduleActionTrigger = null;
    const openScheduleActions = (day, event) => {
        const date = localDate(calendarDateForDay(day));
        scheduleActionTrigger = event.currentTarget;
        scheduleAction.value = { day, audience: 'student', period: 'day', startDate: date, endDate: date };
        nextTick(() => document.getElementById('schedule-pdf-close')?.focus());
    };
    watch(scheduleAction, action => {
        if (action) return;
        scheduleActionTrigger?.focus();
        scheduleActionTrigger = null;
    });
    const scheduleRangeError = computed(() => {
        const action = scheduleAction.value;
        if (action?.period !== 'range') return '';
        const { startDate, endDate } = action;
        if (!startDate || !endDate) return 'Укажите начало и конец периода.';
        if (startDate > endDate) return 'Дата окончания должна быть не раньше даты начала.';
        const year = currentAcademicYear.value;
        if (startDate < year.start_date || endDate > year.end_date) return 'Выберите даты в пределах учебного года.';
        if (startDate === endDate && new Date(`${startDate}T00:00:00`).getDay() === 0) return 'Выберите период, который включает учебный день.';
        return '';
    });
    const scheduleExportParams = computed(() => {
        const action = scheduleAction.value;
        if (!action || !selectedAcademicYearId.value || scheduleRangeError.value) return null;
        const params = new URLSearchParams({ academic_year_id: selectedAcademicYearId.value, week_number: selectedWeek.value });
        if (action.period === 'day') {
            params.set('day', action.day);
            params.set('schedule_date', localDate(calendarDateForDay(action.day)));
        }
        if (action.period === 'range') {
            params.set('week_number', weekForDate(action.startDate));
            if (action.startDate === action.endDate) {
                params.set('day', new Date(`${action.startDate}T00:00:00`).getDay());
                params.set('schedule_date', action.startDate);
            } else {
                params.set('start_date', action.startDate);
                params.set('end_date', action.endDate);
            }
        }
        return params;
    });
    const downloadScheduleAction = () => {
        const params = scheduleExportParams.value;
        if (!params) return;
        const endpoint = scheduleAction.value.audience === 'student' ? '/export/schedule.pdf' : '/export/teachers.pdf';
        window.open(`${endpoint}?${params}`, '_blank', 'noopener');
        scheduleAction.value = null;
    };
    let sendingSchedule = false;
    const broadcastScheduleAction = async () => {
        const action = scheduleAction.value;
        if (sendingSchedule || !scheduleExportParams.value) return;
        const target = action.audience === 'student' ? 'учащимся' : 'преподавателям';
        const period = {
            day: formatDayDate(action.day),
            week: 'всю неделю',
            range: [action.startDate, action.endDate].map(date => date.split('-').reverse().join('.')).join(' — '),
        }[action.period];
        if (!confirm(`Отправить PDF расписания ${target} за ${period}?`)) return;
        const params = new URLSearchParams(scheduleExportParams.value);
        params.set('audience', action.audience);
        const storageKey = `elunavi-telegram-pending:${params}`;
        sendingSchedule = true;
        errorMessage.value = '';
        try {
            let requestKey = localStorage.getItem(storageKey);
            if (!requestKey) {
                requestKey = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
                localStorage.setItem(storageKey, requestKey);
            }
            scheduleAction.value = null;
            const response = await fetch(`/telegram/broadcast-schedule?${params}`, {
                method: 'POST', headers: { 'Idempotency-Key': requestKey },
            });
            const data = await response.json();
            if (!response.ok) {
                errorMessage.value = typeof data.detail === 'string' ? data.detail : 'Не удалось подтвердить публикацию в Telegram';
                return;
            }
            if (localStorage.getItem(storageKey) === requestKey) localStorage.removeItem(storageKey);
            const queued = Number(data.queued ?? data.pending ?? 0);
            if (data.job_id && queued === 0) {
                alert('Рассылка не отправлена: нет подписчиков с выбранной ролью. Попросите пользователей выбрать роль через /role в боте.');
            } else if (data.job_id) {
                alert(`PDF поставлен в очередь для ${queued} подписчиков. Номер рассылки: ${data.job_id}.`);
            } else if (data.publication_id) {
                alert(`Расписание принято ботом. Номер публикации: ${data.publication_id}.`);
            } else {
                alert(`Рассылка завершена: отправлено ${data.delivered}, ошибок ${data.failed}.`);
            }
        } catch {
            errorMessage.value = 'Не удалось подтвердить публикацию в Telegram. Повторите запрос с тем же периодом и получателями.';
        } finally {
            sendingSchedule = false;
        }
    };
    return { groups, teachers, rooms, plans, schedule, allSchedule, curatorHours, curatorOverrides, daysOff, groupBreakDays, terms, academicYears, selectedAcademicYearId, academicYearLoading, selectAcademicYear, selectedGroupId, selectedTermId, selectedWeek, selectedDate, isArchived, isArchivedAll, isGenerating, generationProgress, generationCompleted, generationTotal, generationNotice, generationPreflight, preflightLoading, generationJobId, cancellationPending, cancellationError, cancelGeneration, modalMode, form, selectedPlanId, selectedPlan, isOverlapPlan, overlapTeacherIds, lessonError, slotOptionsLoading, activeCardId, curatorEdit, generationScope, eligibleGenerationSettings, generationGroupMode, generationGroupIds, generationGroupSearch, matchingGenerationGroups, generationGroupLabel, setGenerationGroupMode, toggleGenerationGroup, scheduleAction, scheduleAudiences, schedulePeriods, scheduleRangeError, scheduleExportParams, currentAcademicYear, groupPlans, errorMessage, currentGroupTerms, currentTermWeeks, currentTerm, selectTerm, availableTimeSlots, availableTeachers, availableTeachers2, availableRooms, availableRooms2, getDayName, getTeacherName, getTeacherNames, getRoomNames, getEntries, hasActiveEntry, curatorHourAt, hiddenCuratorHourAt, curatorTeacherName, curatorRoomName, curatorCardId, openCuratorEdit, saveCuratorEdit, removeCuratorHourFromGroup, removeCuratorHourForAllGroups, restoreCuratorHourForGroup, onPlanChange, updateRoomFromTeacher, openCreateModal, openEditModal, toggleCardActions, deleteCardEntry, saveEntry, deleteEntry, toggleArchive, toggleArchiveAll, currentGroupNumber, currentGroupWeeklyHours, currentWeekActualHours, currentGroupSemesterWeeks, showSaturday, changeWeeklyHoursPrompt, generationTerms, generationDates, setGenerationDate, generationLabel, openGenerationDialog, selectGenerationScope, generateScheduleAll, openScheduleActions, downloadScheduleAction, broadcastScheduleAction, formatDayDate, isBeforeTermStart };
} }).component('searchable-select', SearchableSelect).mount('#app');
