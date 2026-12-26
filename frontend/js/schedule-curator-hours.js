function useScheduleCuratorHours({
    curatorHours, curatorOverrides, daysOff, groupBreakDays, localDate, calendarDateForDay,
    currentGroup, currentGroupNumber, currentTerm, getTeacherName, isArchived, activeCardId, errorMessage,
    selectedGroupId, selectedAcademicYearId, loadCuratorOverrides,
}) {
    const { ref, watch } = Vue;

    const curatorEdit = ref(null);
    watch(selectedGroupId, () => {
        curatorEdit.value = null;
        activeCardId.value = null;
    });

    const curatorHourForDate = (day, slot) => {
        const groupId = Number(selectedGroupId.value);
        const atSlot = curatorHours.value.filter(item => item.day_of_week === day && slot >= item.time_slot && slot < item.time_slot + item.duration);
        const hour = atSlot.find(item => Number(item.group_id) === groupId && groupId)
            ?? atSlot.find(item => !item.group_id);
        if (!hour) return null;
        const date = calendarDateForDay(day);
        if (!date) return null;
        const scheduleDate = localDate(date);
        const term = currentTerm.value;
        if (!term || scheduleDate < term.start_date || scheduleDate > term.end_date) return null;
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
        const response = await fetch(`/group-curator-hour-overrides/${selectedGroupId.value}/${curatorEdit.value.curator_hour_id}?academic_year_id=${selectedAcademicYearId.value}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ schedule_date: curatorEdit.value.schedule_date, teacher_id: curatorEdit.value.teacher_id || null, room_name: curatorEdit.value.room_name || null, is_hidden: false }) });
        if (!response.ok) { const data = await response.json().catch(() => ({})); errorMessage.value = data.detail || 'Не удалось сохранить изменения'; return; }
        curatorEdit.value = null; await loadCuratorOverrides();
    };
    const removeCuratorHourFromGroup = async hour => {
        if (!confirm(`Удалить «${hour.hour_type === 'information' ? 'Информационный' : 'Кураторский'} час» только из расписания группы ${currentGroupNumber.value}?`)) return;
        const response = await fetch(`/group-curator-hour-overrides/${selectedGroupId.value}/${hour.source_id}?academic_year_id=${selectedAcademicYearId.value}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ schedule_date: hour.schedule_date, is_hidden: true }) });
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
        const response = await fetch(`/group-curator-hour-overrides/${selectedGroupId.value}/${hour.source_id}?academic_year_id=${selectedAcademicYearId.value}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ schedule_date: hour.schedule_date, is_hidden: false }) });
        if (!response.ok) { const data = await response.json().catch(() => ({})); errorMessage.value = data.detail || 'Не удалось вернуть час'; return; }
        await loadCuratorOverrides();
    };

    return {
        curatorEdit, curatorHourAt, hiddenCuratorHourAt, curatorTeacherName, curatorRoomName,
        curatorCardId, openCuratorEdit, saveCuratorEdit, removeCuratorHourFromGroup,
        removeCuratorHourForAllGroups, restoreCuratorHourForGroup,
    };
}
