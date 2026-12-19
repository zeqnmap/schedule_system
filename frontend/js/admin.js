const { createApp, ref, computed, onMounted, watch } = Vue;
createApp({ render: window.elunaviRenders["admin.html"], setup() {
    const groups = ref([]), subjects = ref([]), teachers = ref([]), rooms = ref([]), plans = ref([]), terms = ref([]), auditLogs = ref([]);
    const editingPlanId = ref(null), activeYear = ref(null), loading = ref(true);
    const selectedGroupId = ref(null), selectedTermId = ref(null), filterGroupSearch = ref('');
    const emptyForm = () => ({ group_id: null, term_id: null, subject_name: '', total_hours: null, max_weekly_hours: 4, teacher_id: null, teacher2_id: null, teacher_hours: null, teacher2_hours: null, room_name: null, room2_name: null, auto_schedule: true, requires_room: true });
    const form = ref(emptyForm());
    const availableSecondRooms = computed(() => rooms.value.filter(room => room.name !== form.value.room_name));
    watch(() => form.value.room_name, roomName => { if (form.value.room2_name === roomName) form.value.room2_name = null; });
    watch(() => form.value.requires_room, requiresRoom => { if (!requiresRoom) { form.value.room_name = null; form.value.room2_name = null; } });
    const errorMessage = ref('');
    const fetchAudit = async () => { const response = await fetch('/audit-logs?limit=100'); if (response.ok) auditLogs.value = await response.json(); };
    const fetchData = async () => {
        loading.value = true;
        plans.value = [];
        terms.value = [];
        try {
            const [year, gRes, sRes, tRes, rRes] = await Promise.all([
                fetchActiveAcademicYear(), fetch('/groups/'), fetch('/subjects/'), fetch('/teachers/'), fetch('/rooms/'),
            ]);
            if (activeYear.value?.id !== year?.id) selectedTermId.value = null;
            activeYear.value = year;
            if (gRes.ok) groups.value = await gRes.json();
            if (sRes.ok) subjects.value = await sRes.json();
            if (tRes.ok) teachers.value = await tRes.json();
            if (rRes.ok) rooms.value = await rRes.json();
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
    onMounted(async () => { await fetchData(); await fetchAudit(); });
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
    const savePlan = async () => { if (!activeYear.value || !termsForForm.value.some(term => term.id === form.value.term_id)) return;
        errorMessage.value = ''; try {
        const url = editingPlanId.value ? `/course_plans/${editingPlanId.value}` : '/course_plans/';
        const res = await fetch(url, { method: editingPlanId.value ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(form.value) });
        if (res.ok) { resetForm(); await fetchData(); } else errorMessage.value = (await res.json()).detail || 'Ошибка сохранения плана';
    } catch (e) { errorMessage.value = 'Ошибка связи с сервером'; } };
    const editPlan = p => { editingPlanId.value = p.id; form.value = { ...p, auto_schedule: p.auto_schedule !== false, requires_room: p.requires_room !== false }; };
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
    return { activeYear, loading, groups, subjects, teachers, rooms, availableSecondRooms, plans, terms, auditLogs, form, editingPlanId, errorMessage, selectedGroupId, selectedTermId, filterGroupSearch, filteredGroups, availableFilterTerms, filteredPlans, termsForForm, getTermName, formatDate, formatDateTime, savePlan, editPlan, resetForm, deletePlan, getGroupNumber, getTeacherName, fetchAudit };
} }).component('searchable-select', SearchableSelect).mount('#app');
