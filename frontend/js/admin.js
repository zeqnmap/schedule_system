const { createApp, ref, computed, onMounted, watch } = Vue;
createApp({ render: window.elunaviRenders["admin.html"], setup() {
    const groups = ref([]), subjects = ref([]), teachers = ref([]), rooms = ref([]), plans = ref([]), terms = ref([]);
    const editingPlanId = ref(null), activeYear = ref(null), loading = ref(true);
    const selectedGroupId = ref(null), selectedTermId = ref(null), filterGroupSearch = ref('');
    const emptyForm = () => ({ group_id: null, term_id: null, subject_name: '', total_hours: null, max_weekly_hours: 4, teacher_id: null, teacher2_id: null, teacher_hours: null, teacher2_hours: null, room_name: null, room2_name: null, auto_schedule: true, requires_room: true });
    const form = ref(emptyForm());
    const availableSecondRooms = computed(() => rooms.value.filter(room => room.name !== form.value.room_name));
    watch(() => form.value.room_name, roomName => { if (form.value.room2_name === roomName) form.value.room2_name = null; });
    watch(() => form.value.requires_room, requiresRoom => { if (!requiresRoom) { form.value.room_name = null; form.value.room2_name = null; } });
    const errorMessage = ref('');
    const fetchData = async () => {
        loading.value = true;
        plans.value = [];
        terms.value = [];
        try {
            const year = await fetchActiveAcademicYear();
            if (activeYear.value?.id !== year?.id) selectedTermId.value = null;
            activeYear.value = year;
            [groups.value, subjects.value, teachers.value, rooms.value] = await Promise.all([
                fetchYearResource('groups', year?.id), fetchYearResource('subjects', year?.id),
                fetchYearResource('teachers', year?.id), fetchYearResource('rooms', year?.id),
            ]);
            if (!year) return;
            const yearParam = `?academic_year_id=${year.id}`;
            const [pRes, termRes] = await Promise.all([
                fetch(`/course_plans/${yearParam}`), fetch(`/group-terms/${yearParam}`),
            ]);
            if (!pRes.ok || !termRes.ok) throw new Error('Не удалось загрузить учебные планы.');
            [plans.value, terms.value] = await Promise.all([pRes.json(), termRes.json()]);
        } catch (error) {
            errorMessage.value = error.message || 'Ошибка подключения к серверу API';
        } finally {
            loading.value = false;
        }
    };
    onMounted(fetchData);
    const getGroupNumber = id => groups.value.find(g => g.id === id)?.number || id;
    const getTeacherName = id => teachers.value.find(t => t.id === id)?.name || id;
    const termsForForm = Vue.computed(() => terms.value.filter(term => Number(term.group_id) === Number(form.value.group_id)));
    const availableFilterTerms = computed(() => selectedGroupId.value
        ? terms.value.filter(term => Number(term.group_id) === Number(selectedGroupId.value))
        : []);
    const filteredGroups = computed(() => {
        const query = filterGroupSearch.value.trim().toLocaleLowerCase();
        return query ? groups.value.filter(group => String(group.number).toLocaleLowerCase().includes(query)) : groups.value;
    });
    const filteredPlans = computed(() => plans.value.filter(plan =>
        (!selectedGroupId.value || Number(plan.group_id) === Number(selectedGroupId.value)) &&
        (!selectedTermId.value || Number(plan.term_id) === Number(selectedTermId.value))
    ));
    watch(selectedGroupId, () => { selectedTermId.value = null; });
    const getTermName = id => terms.value.find(term => Number(term.id) === Number(id))?.name || 'Семестр не выбран';
    const hasImportedVacancy = computed(() => !form.value.teacher2_id && Number(form.value.teacher2_hours) > 0);
    const allocation = value => value === '' ? null : value;
    const manualHoursRequired = computed(() => {
        if (hasImportedVacancy.value) return true;
        const { teacher2_id, total_hours, teacher_hours, teacher2_hours } = form.value;
        return Boolean(teacher2_id) && [teacher_hours, teacher2_hours].some(
            value => (allocation(value) ?? total_hours) !== total_hours
        );
    });
    const onTeacherChange = () => { form.value.teacher_hours = null; };
    const onSecondTeacherChange = () => { form.value.teacher2_hours = null; };
    const savePlan = async () => {
        if (!activeYear.value || !termsForForm.value.some(term => term.id === form.value.term_id)) return;
        errorMessage.value = '';
        const payload = {
            ...form.value,
            teacher_hours: allocation(form.value.teacher_hours),
            teacher2_hours: allocation(form.value.teacher2_hours),
        };
        try {
            const url = editingPlanId.value ? `/course_plans/${editingPlanId.value}` : '/course_plans/';
            const res = await fetch(url, {
                method: editingPlanId.value ? 'PUT' : 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (res.ok) {
                resetForm();
                await fetchData();
            } else {
                const { detail } = await res.json();
                errorMessage.value = typeof detail === 'string' ? detail : 'Проверьте значения полей плана';
            }
        } catch {
            errorMessage.value = 'Ошибка связи с сервером';
        }
    };
    const editPlan = p => {
        editingPlanId.value = p.id;
        form.value = {
            ...p,
            teacher_hours: p.teacher2_id || p.teacher2_hours > 0 ? p.teacher_hours : null,
            auto_schedule: p.auto_schedule !== false,
            requires_room: p.requires_room !== false,
        };
    };
    const resetForm = () => { editingPlanId.value = null; form.value = emptyForm(); };
    const deletePlan = async id => {
        if (!confirm('Точно удалить этот план?')) return;
        errorMessage.value = '';
        try {
            const response = await fetch(`/course_plans/${id}`, { method: 'DELETE' });
            if (response.ok) await fetchData();
            else errorMessage.value = (await response.json()).detail || 'Ошибка удаления плана';
        } catch {
            errorMessage.value = 'Ошибка связи с сервером';
        }
    };
    return { activeYear, loading, groups, subjects, teachers, rooms, availableSecondRooms, plans, terms, form, editingPlanId, errorMessage, selectedGroupId, selectedTermId, filterGroupSearch, filteredGroups, availableFilterTerms, filteredPlans, termsForForm, getTermName, formatDate, savePlan, editPlan, resetForm, deletePlan, hasImportedVacancy, manualHoursRequired, onTeacherChange, onSecondTeacherChange, getGroupNumber, getTeacherName };
} }).component('searchable-select', SearchableSelect).mount('#app');
