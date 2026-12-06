const { createApp, ref, computed, nextTick, onMounted } = Vue;

createApp({
    setup() {
        const rooms = ref([]);
        const teachers = ref([]);
        const workloads = ref({});
        const workloadStatus = ref('loading');
        let workloadRequest = 0;
        const errorMessage = ref('');
        const weekDays = [
            { id: 1, name: 'Пн' }, { id: 2, name: 'Вт' }, { id: 3, name: 'Ср' },
            { id: 4, name: 'Чт' }, { id: 5, name: 'Пт' }, { id: 6, name: 'Сб' }
        ];
        const defaultWorkingDays = [1, 2, 3, 4, 5];
        const newRoom = ref({ name: '', max_simultaneous_groups: 1 });
        const editingRoomId = ref(null);
        const newTeacher = ref({ name: '', room_id: null, max_hours_per_week: 30, working_days: defaultWorkingDays });
        const editingTeacherId = ref(null);
        const teacherForm = ref(null);
        const teacherNameInput = ref(null);
        const vacationEditorId = ref(null);
        const vacations = ref([]);
        const vacationForm = ref({ start_date: '', end_date: '' });
        const activeYear = ref(null);
        const vacationMonth = ref('');
        const localDate = value => `${value.getFullYear()}-${String(value.getMonth() + 1).padStart(2, '0')}-${String(value.getDate()).padStart(2, '0')}`;
        const today = new Date();
        today.setDate(today.getDate() - (today.getDay() + 6) % 7);
        const workloadWeek = ref(localDate(today));
        const workloadDate = ref(localDate(new Date()));
        const workloadWeekEnd = computed(() => { const day = new Date(`${workloadWeek.value}T12:00:00`); day.setDate(day.getDate() + 6); return localDate(day); });
        const selectWorkloadWeek = () => {
            if (!workloadDate.value) return;
            const day = new Date(`${workloadDate.value}T12:00:00`);
            day.setDate(day.getDate() - (day.getDay() + 6) % 7);
            workloadWeek.value = localDate(day);
            fetchWorkloads();
        };

        const fetchWorkloads = async () => {
            const request = ++workloadRequest;
            workloadStatus.value = 'loading';
            const params = new URLSearchParams({ week_start: workloadWeek.value });
            try {
                const response = await fetch(`/teachers-workload/week?${params}`);
                if (!response.ok) throw new Error('Workload request failed');
                const items = await response.json();
                if (request === workloadRequest) {
                    workloads.value = Object.fromEntries(items.map(item => [item.id, item]));
                    workloadStatus.value = 'ready';
                }
            } catch {
                if (request === workloadRequest) workloadStatus.value = 'error';
            }
        };

        const fetchData = async () => {
            const [rRes, tRes, yRes] = await Promise.all([fetch('/rooms/'), fetch('/teachers/'), fetch('/academic-years/')]);
            if (rRes.ok) rooms.value = await rRes.json();
            if (tRes.ok) teachers.value = await tRes.json();
            if (yRes.ok) {
                const years = await yRes.json();
                activeYear.value = years.find(year => year.is_active) || null;
            }
            const refreshVacations = async () => {
                if (!activeYear.value) return;
                const response = await fetch(`/teacher-vacations/?academic_year_id=${activeYear.value.id}`);
                if (response.ok) vacations.value = await response.json();
            };
            await Promise.all([fetchWorkloads(), refreshVacations()]);
        };
        onMounted(fetchData);

        const availableRooms = computed(() => {
            const occupiedRoomIds = teachers.value.filter(t => t.id !== editingTeacherId.value).map(t => t.room_id).filter(id => id !== null);
            return rooms.value.filter(r => !occupiedRoomIds.includes(r.id));
        });
        const getRoomName = id => rooms.value.find(r => r.id === id)?.name || '???';
        const getRoomOccupant = roomId => teachers.value.find(t => t.room_id === roomId)?.name || null;
        const emptyWorkload = { week_hours: 0, lesson_hours: 0, curator_hours: 0, subjects: [] };
        const workload = teacher => workloads.value[teacher.id] || emptyWorkload;
        const formatDate = value => value.split('-').reverse().join('.');
        const selectedVacationMonth = computed(() => new Date(`${vacationMonth.value || activeYear.value?.start_date?.slice(0, 7) || '2026-09'}-01T00:00:00`));
        const vacationMonthTitle = computed(() => selectedVacationMonth.value.toLocaleDateString('ru-RU', { month: 'long', year: 'numeric' }));
        const vacationCalendarDays = computed(() => { const month = selectedVacationMonth.value, first = new Date(month.getFullYear(), month.getMonth(), 1), offset = (first.getDay() + 6) % 7, count = new Date(month.getFullYear(), month.getMonth() + 1, 0).getDate(); return Array.from({ length: offset + count }, (_, index) => { if (index < offset) return null; const value = localDate(new Date(month.getFullYear(), month.getMonth(), index - offset + 1)); return { value, number: Number(value.slice(-2)), outside: !activeYear.value || value < activeYear.value.start_date || value > activeYear.value.end_date, selected: value === vacationForm.value.start_date || value === vacationForm.value.end_date, between: Boolean(vacationForm.value.start_date && vacationForm.value.end_date && value > vacationForm.value.start_date && value < vacationForm.value.end_date) }; }); });
        const normalizeDays = days => String(days || '1,2,3,4,5').split(',').map(Number).filter(Number.isInteger);
        const formatWorkingDays = days => normalizeDays(days).map(day => weekDays.find(item => item.id === day)?.name).filter(Boolean).join(', ') || 'Дни не выбраны';

        const saveRoom = async () => {
            const trimmedName = newRoom.value.name.trim();
            if (!trimmedName) return;
            const payload = { name: trimmedName, max_simultaneous_groups: Number(newRoom.value.max_simultaneous_groups) || 1 };
            const response = await fetch(editingRoomId.value ? `/rooms/${editingRoomId.value}` : '/rooms/', { method: editingRoomId.value ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
            if (!response.ok) { errorMessage.value = (await response.json().catch(() => ({}))).detail || 'Не удалось сохранить кабинет'; return; }
            resetRoomForm();
            fetchData();
        };
        const editRoom = room => { editingRoomId.value = room.id; newRoom.value = { name: room.name, max_simultaneous_groups: room.max_simultaneous_groups || 1 }; };
        const resetRoomForm = () => { editingRoomId.value = null; newRoom.value = { name: '', max_simultaneous_groups: 1 }; };
        const deleteRoom = async id => {
            if (!confirm('Точно удалить этот кабинет?')) return;
            await fetch(`/rooms/${id}`, { method: 'DELETE' });
            fetchData();
        };
        const saveTeacher = async () => {
            const payload = { ...newTeacher.value, working_days: newTeacher.value.working_days.join(',') };
            const url = editingTeacherId.value ? `/teachers/${editingTeacherId.value}` : '/teachers/';
            const method = editingTeacherId.value ? 'PUT' : 'POST';
            const response = await fetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
            if (!response.ok) { errorMessage.value = (await response.json().catch(() => ({}))).detail || 'Не удалось сохранить преподавателя'; return; }
            resetTeacherForm();
            fetchData();
        };
        const editTeacher = async t => {
            editingTeacherId.value = t.id;
            newTeacher.value = { name: t.name, room_id: t.room_id, max_hours_per_week: t.max_hours_per_week, working_days: normalizeDays(t.working_days) };
            await nextTick();
            const behavior = window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth';
            teacherForm.value?.scrollIntoView({ block: 'start', behavior });
            teacherNameInput.value?.focus({ preventScroll: true });
        };
        const resetTeacherForm = () => {
            editingTeacherId.value = null;
            newTeacher.value = { name: '', room_id: null, max_hours_per_week: 30, working_days: [...defaultWorkingDays] };
        };
        const deleteTeacher = async id => {
            if (!confirm('Точно удалить преподавателя?')) return;
            await fetch(`/teachers/${id}`, { method: 'DELETE' });
            fetchData();
        };
        const openVacationEditor = teacher => {
            vacationEditorId.value = teacher.id;
            vacationForm.value = { start_date: '', end_date: '' };
            vacationMonth.value = activeYear.value?.start_date?.slice(0, 7) || '';
        };
        const closeVacationEditor = () => { vacationEditorId.value = null; vacationForm.value = { start_date: '', end_date: '' }; };
        const teacherVacations = teacher => vacations.value.filter(vacation => vacation.teacher_id === teacher.id);
        const saveVacation = async teacher => {
            if (!activeYear.value || !vacationForm.value.start_date || !vacationForm.value.end_date) return;
            const response = await fetch('/teacher-vacations/', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ teacher_id: teacher.id, academic_year_id: activeYear.value.id, ...vacationForm.value }) });
            if (!response.ok) { errorMessage.value = (await response.json().catch(() => ({}))).detail || 'Не удалось сохранить отпуск'; return; }
            closeVacationEditor(); await fetchData();
        };
        const deleteVacation = async id => { const response = await fetch(`/teacher-vacations/${id}`, { method: 'DELETE' }); if (response.ok) await fetchData(); };
        const selectVacationDate = day => { if (!day || day.outside) return; if (!vacationForm.value.start_date || vacationForm.value.end_date) { vacationForm.value = { start_date: day.value, end_date: '' }; return; } vacationForm.value.end_date = day.value >= vacationForm.value.start_date ? day.value : vacationForm.value.start_date; vacationForm.value.start_date = day.value >= vacationForm.value.start_date ? vacationForm.value.start_date : day.value; };
        const previousVacationMonth = () => { const value = selectedVacationMonth.value; vacationMonth.value = localDate(new Date(value.getFullYear(), value.getMonth() - 1, 1)).slice(0, 7); };
        const nextVacationMonth = () => { const value = selectedVacationMonth.value; vacationMonth.value = localDate(new Date(value.getFullYear(), value.getMonth() + 1, 1)).slice(0, 7); };

        return { rooms, teachers, weekDays, newRoom, editingRoomId, newTeacher, editingTeacherId, teacherForm, teacherNameInput, vacationEditorId, vacationForm, activeYear, vacationMonth, vacationMonthTitle, vacationCalendarDays, availableRooms, saveRoom, editRoom, resetRoomForm, deleteRoom, saveTeacher, editTeacher, resetTeacherForm, deleteTeacher, openVacationEditor, closeVacationEditor, saveVacation, deleteVacation, selectVacationDate, previousVacationMonth, nextVacationMonth, teacherVacations, getRoomName, getRoomOccupant, formatWorkingDays, workload, workloadDate, workloadWeek, workloadWeekEnd, selectWorkloadWeek, workloadStatus, formatDate, errorMessage };
    }
}).component('searchable-select', SearchableSelect).mount('#app');
