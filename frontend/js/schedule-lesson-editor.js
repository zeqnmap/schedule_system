function useScheduleLessonEditor({
    modalMode, activeCardId, plans, teachers, rooms, allSchedule,
    selectedGroupId, selectedTermId, selectedWeek, isArchived, curatorHourAt, hasActiveEntry, visibleSlotCount,
    fetchSchedule, errorMessage,
}) {
    const { ref, computed, watch } = Vue;

    const form = ref({});
    const selectedPlanId = ref(null);
    const slotOptions = ref({ plans: [], teachers: [], rooms: [] }), slotOptionsLoading = ref(false);
    const lessonError = ref('');
    let slotOptionsRequestId = 0;

    const isOverlapPlan = plan => !slotOptions.value.plans.includes(plan.id)
        && Boolean(slotOptions.value.overlap_plans?.[plan.id]?.length);
    const groupPlans = computed(() => plans.value.filter(plan =>
        Number(plan.group_id) === Number(form.value.group_id) && Number(plan.term_id) === Number(form.value.term_id)
        && (slotOptions.value.plans.includes(plan.id) || isOverlapPlan(plan))
    ));
    const selectedPlan = computed(() => groupPlans.value.find(plan => plan.id === selectedPlanId.value) || null);
    const overlapTeacherIds = computed(() => slotOptions.value.overlap_plans?.[selectedPlanId.value] || []);
    const splitWorkload = computed(() => {
        const plan = selectedPlan.value;
        return Boolean(plan?.teacher2_id && plan.teacher_id && plan.teacher_id !== plan.teacher2_id
            && [plan.teacher_hours, plan.teacher2_hours].some(hours => (hours ?? plan.total_hours) !== plan.total_hours));
    });

    const updateRoomFromTeacher = () => { const teacher = teachers.value.find(t => Number(t.id) === Number(form.value.teacher_id)); if (teacher && availableRooms.value.some(room => room.name === teacher.room_name)) form.value.room_name = teacher.room_name; else if (!availableRooms.value.some(room => room.name === form.value.room_name)) form.value.room_name = availableRooms.value[0]?.name || ''; if (form.value.room2_name === form.value.room_name) form.value.room2_name = null; };
    const sameSlotEntries = computed(() => allSchedule.value.filter(entry => entry.day_of_week === Number(form.value.day_of_week) && entry.time_slot === Number(form.value.time_slot) && entry.id !== form.value.id));
    const availableTimeSlots = computed(() => {
        const day = Number(form.value.day_of_week);
        if (!day) return [];
        return Array.from({ length: visibleSlotCount.value }, (_, index) => index + 1).filter(slot => {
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
        const primaryChoices = splitWorkload.value
            ? [plan.teacher_hours !== 0 ? plan.teacher_id : null, plan.teacher2_hours !== 0 ? plan.teacher2_id : null]
            : [plan.teacher_id ?? plan.teacher2_id];
        form.value.teacher_id = primaryChoices.find(id => slotOptions.value.teachers.includes(id))
            ?? primaryChoices.find(id => availableTeachers.value.some(teacher => teacher.id === id))
            ?? null;
        form.value.teacher2_id = !splitWorkload.value && availableTeachers2.value.some(teacher => teacher.id === plan.teacher2_id)
            ? plan.teacher2_id : null;
        if (plan.requires_room === false) {
            form.value.room_name = 'Без кабинета';
            form.value.room2_name = null;
            return;
        }
        form.value.room_name = availableRooms.value.some(room => room.name === plan.room_name) ? plan.room_name : '';
        form.value.room2_name = !splitWorkload.value && availableRooms2.value.some(room => room.name === plan.room2_name) ? plan.room2_name : null;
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
    const removeLesson = async (id, feedback) => {
        feedback.value = '';
        const response = await fetch(`/schedule/${id}`, { method: 'DELETE' });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            feedback.value = data.detail || 'Не удалось удалить занятие';
            return false;
        }
        await fetchSchedule();
        return true;
    };
    const deleteEntry = async () => {
        if (confirm('ВНИМАНИЕ! Это полностью сотрет урок из базы. Продолжить?')
            && await removeLesson(form.value.id, lessonError)) modalMode.value = null;
    };
    const deleteCardEntry = async entry => {
        if (confirm('Удалить занятие без возможности восстановления?')
            && await removeLesson(entry.id, errorMessage)) activeCardId.value = null;
    };

    return {
        modalMode, form, selectedPlanId, selectedPlan, isOverlapPlan, overlapTeacherIds, splitWorkload,
        lessonError, slotOptionsLoading, groupPlans, availableTimeSlots, availableTeachers,
        availableTeachers2, availableRooms, availableRooms2, openCreateModal, openEditModal,
        toggleCardActions, deleteCardEntry, saveEntry, deleteEntry, onPlanChange,
        updateRoomFromTeacher,
    };
}
