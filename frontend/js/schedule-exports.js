function useScheduleExports({
    currentAcademicYear, selectedAcademicYearId, selectedWeek, localDate, calendarDateForDay,
    weekForDate, formatDayDate, errorMessage, visibleSlotCount, selectedGroupId,
}) {
    const { ref, computed, watch, nextTick } = Vue;

    const scheduleAction = ref(null);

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
        if (!scheduleExportParams.value) return;
        const params = new URLSearchParams(scheduleExportParams.value);
        params.set('grid_slots', visibleSlotCount.value);
        params.set('grid_week_number', selectedWeek.value);
        if (selectedGroupId.value) params.set('grid_group_id', selectedGroupId.value);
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

    return {
        scheduleAction, scheduleAudiences, schedulePeriods, scheduleRangeError,
        scheduleExportParams, openScheduleActions, downloadScheduleAction, broadcastScheduleAction,
    };
}
