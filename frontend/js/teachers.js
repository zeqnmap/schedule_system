const { createApp, ref, computed, nextTick, onMounted } = Vue;

createApp({ render: window.elunaviRenders["teachers.html"],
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
        const newTeacher = ref({ name: '', room_id: null, max_hours_per_week: 30, working_days: defaultWorkingDays });
        const editingTeacherId = ref(null);
        const formBusy = ref(false), formMessage = ref(''), formAvailable = ref(false);
        const teacherNameInput = ref(null);
        const teacherPicker = ref(null), pickerTrigger = ref(null), pickerOpen = ref(false);
        const pickerBusy = ref(false), pickerLoading = ref(false), pickerError = ref('');
        const allCatalogTeachers = ref([]), selectedCatalogTeacher = ref(null);
        const catalogTeachers = computed(() => {
            const current = new Set(teachers.value.map(teacher => teacher.id));
            return allCatalogTeachers.value.filter(teacher => !current.has(teacher.id));
        });
        let pickerRequest = 0;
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
            if (!activeYear.value) {
                workloads.value = {};
                workloadStatus.value = 'no-year';
                return;
            }
            workloadStatus.value = 'loading';
            const params = new URLSearchParams({ week_start: workloadWeek.value, academic_year_id: activeYear.value.id });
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

        const fetchData = async (year = undefined) => {
            vacations.value = [];
            try {
                activeYear.value = year === undefined ? await fetchActiveAcademicYear() : year;
                if (activeYear.value) formAvailable.value = true;
                [rooms.value, teachers.value] = await Promise.all([
                    fetchYearResource('rooms', activeYear.value?.id),
                    fetchYearResource('teachers', activeYear.value?.id),
                ]);
            } catch (error) {
                activeYear.value = null;
                workloads.value = {};
                workloadStatus.value = 'error';
                errorMessage.value = error.message;
                return;
            }
            const refreshVacations = async () => {
                if (!activeYear.value) return;
                const response = await fetch(`/teacher-vacations/?academic_year_id=${activeYear.value.id}`);
                if (response.ok) vacations.value = await response.json();
            };
            await Promise.all([fetchWorkloads(), refreshVacations()]);
        };
        onMounted(fetchData);

        const checkTeacherYear = async expectedYear => {
            const current = await fetchActiveAcademicYear();
            if (current?.id === expectedYear.id) return;
            await fetchData(current);
            if (!catalogTeachers.value.some(teacher => teacher.id === selectedCatalogTeacher.value)) {
                selectedCatalogTeacher.value = null;
            }
            throw new Error(current
                ? `Активный год изменился на «${current.name}». Проверьте форму и повторите сохранение.`
                : 'Активный учебный год изменился. Активируйте год перед сохранением.');
        };

        const openTeacherPicker = async () => {
            if (!activeYear.value || pickerBusy.value) return;
            const request = ++pickerRequest;
            pickerOpen.value = true;
            pickerLoading.value = true;
            pickerError.value = '';
            allCatalogTeachers.value = [];
            selectedCatalogTeacher.value = null;
            teacherPicker.value.showModal();
            try {
                const response = await fetch('/teachers/');
                if (!response.ok) throw new Error('Не удалось загрузить преподавателей из базы.');
                const all = await response.json();
                if (request === pickerRequest) allCatalogTeachers.value = all;
            } catch (reason) {
                if (request === pickerRequest) pickerError.value = reason.message;
            } finally {
                if (request === pickerRequest) pickerLoading.value = false;
            }
        };
        const closeTeacherPicker = () => {
            pickerRequest++;
            pickerOpen.value = false;
            pickerTrigger.value?.focus();
        };
        const cancelTeacherPicker = event => {
            if (pickerBusy.value) event.preventDefault();
        };
        const addCatalogTeacher = async () => {
            const year = activeYear.value;
            if (!year || !selectedCatalogTeacher.value || pickerBusy.value) return;
            pickerBusy.value = true;
            pickerError.value = '';
            try {
                await checkTeacherYear(year);
                try {
                    await catalogRequest(`/academic-years/${year.id}/catalog/teachers?active_only=true`, 'POST', {
                        ids: [selectedCatalogTeacher.value],
                    });
                } catch (reason) {
                    await checkTeacherYear(year);
                    throw reason;
                }
                teacherPicker.value.close();
                await fetchData();
            } catch (reason) {
                pickerError.value = reason.message;
            } finally {
                pickerBusy.value = false;
                if (!teacherPicker.value.open) pickerTrigger.value?.focus();
            }
        };

        const availableRooms = computed(() => {
            const occupiedRoomIds = teachers.value.filter(t => t.id !== editingTeacherId.value).map(t => t.room_id).filter(id => id !== null);
            return rooms.value.filter(r => !occupiedRoomIds.includes(r.id));
        });
        const getRoomName = id => rooms.value.find(r => r.id === id)?.name || '???';
        const emptyWorkload = { week_hours: 0, lesson_hours: 0, curator_hours: 0, subjects: [] };
        const workload = teacher => workloads.value[teacher.id] || emptyWorkload;
        const selectedVacationMonth = computed(() => new Date(`${vacationMonth.value || activeYear.value?.start_date?.slice(0, 7) || new Date().toISOString().slice(0, 7)}-01T00:00:00`));
        const vacationMonthTitle = computed(() => selectedVacationMonth.value.toLocaleDateString('ru-RU', { month: 'long', year: 'numeric' }));
        const vacationCalendarDays = computed(() => { const month = selectedVacationMonth.value, first = new Date(month.getFullYear(), month.getMonth(), 1), offset = (first.getDay() + 6) % 7, count = new Date(month.getFullYear(), month.getMonth() + 1, 0).getDate(); return Array.from({ length: offset + count }, (_, index) => { if (index < offset) return null; const value = localDate(new Date(month.getFullYear(), month.getMonth(), index - offset + 1)); return { value, number: Number(value.slice(-2)), outside: !activeYear.value || value < activeYear.value.start_date || value > activeYear.value.end_date, selected: value === vacationForm.value.start_date || value === vacationForm.value.end_date, between: Boolean(vacationForm.value.start_date && vacationForm.value.end_date && value > vacationForm.value.start_date && value < vacationForm.value.end_date) }; }); });
        const normalizeDays = days => String(days || '1,2,3,4,5').split(',').map(Number).filter(Number.isInteger);
        const formatWorkingDays = days => normalizeDays(days).map(day => weekDays.find(item => item.id === day)?.name).filter(Boolean).join(', ') || 'Дни не выбраны';

        const saveTeacher = async () => {
            const year = activeYear.value;
            if (!year || formBusy.value) return;
            formBusy.value = true;
            formMessage.value = '';
            try {
                await checkTeacherYear(year);
                if (editingTeacherId.value && !teachers.value.some(teacher => teacher.id === editingTeacherId.value)) {
                    throw new Error('Этот преподаватель отсутствует в активном году. Добавьте его из базы или отмените редактирование.');
                }
                if (newTeacher.value.room_id != null && !rooms.value.some(room => room.id === newTeacher.value.room_id)) {
                    throw new Error('Выберите кабинет из активного учебного года или оставьте поле пустым.');
                }
                const payload = { ...newTeacher.value, working_days: newTeacher.value.working_days.join(',') };
                const path = editingTeacherId.value ? `/teachers/${editingTeacherId.value}` : '/teachers/';
                const method = editingTeacherId.value ? 'PUT' : 'POST';
                const response = await fetch(`${path}?academic_year_id=${year.id}&active_only=true`, {
                    method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
                });
                if (!response.ok) {
                    if (response.status === 409) await checkTeacherYear(year);
                    const message = (await response.json().catch(() => ({}))).detail;
                    throw new Error(message || 'Не удалось сохранить преподавателя');
                }
                resetTeacherForm();
                await fetchData();
            } catch (reason) {
                formMessage.value = reason.message;
            } finally {
                formBusy.value = false;
            }
        };
        const editTeacher = async t => {
            formMessage.value = '';
            editingTeacherId.value = t.id;
            newTeacher.value = { ...t, working_days: normalizeDays(t.working_days) };
            await nextTick();
            teacherNameInput.value?.focus({ preventScroll: true });
            const behavior = window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth';
            window.scrollTo({ top: 0, behavior });
        };
        const resetTeacherForm = () => {
            formMessage.value = '';
            editingTeacherId.value = null;
            newTeacher.value = { name: '', room_id: null, max_hours_per_week: 30, working_days: [...defaultWorkingDays] };
        };
        const mutateTeacherYear = async (year, path, method, data, onSuccess) => {
            if (formBusy.value) return;
            formBusy.value = true;
            errorMessage.value = '';
            try {
                await checkTeacherYear(year);
                try {
                    await catalogRequest(path, method, data);
                } catch (reason) {
                    if (reason.status === 409) await checkTeacherYear(year);
                    throw reason;
                }
                onSuccess?.();
                await fetchData();
            } catch (reason) {
                if (activeYear.value?.id !== year.id) closeVacationEditor();
                errorMessage.value = reason.message;
            } finally {
                formBusy.value = false;
            }
        };
        const deleteTeacher = async id => {
            const year = activeYear.value;
            if (!year || formBusy.value || !confirm('Убрать преподавателя из учебного года?')) return;
            await mutateTeacherYear(year, `/academic-years/${year.id}/catalog/teachers/${id}?active_only=true`, 'DELETE', undefined, () => {
                if (editingTeacherId.value === id) resetTeacherForm();
            });
        };
        const openVacationEditor = teacher => {
            vacationEditorId.value = teacher.id;
            vacationForm.value = { start_date: '', end_date: '' };
            vacationMonth.value = activeYear.value?.start_date?.slice(0, 7) || '';
        };
        const closeVacationEditor = () => { vacationEditorId.value = null; vacationForm.value = { start_date: '', end_date: '' }; };
        const teacherVacations = teacher => vacations.value.filter(vacation => vacation.teacher_id === teacher.id);
        const saveVacation = async teacher => {
            const year = activeYear.value;
            if (!year || !vacationForm.value.start_date || !vacationForm.value.end_date) return;
            const data = { teacher_id: teacher.id, academic_year_id: year.id, ...vacationForm.value };
            await mutateTeacherYear(year, '/teacher-vacations/?active_only=true', 'POST', data, closeVacationEditor);
        };
        const deleteVacation = async id => {
            const year = activeYear.value;
            if (!year) return;
            await mutateTeacherYear(year, `/teacher-vacations/${id}?active_only=true`, 'DELETE');
        };
        const selectVacationDate = day => { if (!day || day.outside) return; if (!vacationForm.value.start_date || vacationForm.value.end_date) { vacationForm.value = { start_date: day.value, end_date: '' }; return; } vacationForm.value.end_date = day.value >= vacationForm.value.start_date ? day.value : vacationForm.value.start_date; vacationForm.value.start_date = day.value >= vacationForm.value.start_date ? vacationForm.value.start_date : day.value; };
        const previousVacationMonth = () => { const value = selectedVacationMonth.value; vacationMonth.value = localDate(new Date(value.getFullYear(), value.getMonth() - 1, 1)).slice(0, 7); };
        const nextVacationMonth = () => { const value = selectedVacationMonth.value; vacationMonth.value = localDate(new Date(value.getFullYear(), value.getMonth() + 1, 1)).slice(0, 7); };

        return { rooms, teachers, teacherPicker, pickerTrigger, pickerOpen, pickerBusy, pickerLoading, pickerError,
            catalogTeachers, selectedCatalogTeacher, formBusy, formMessage, formAvailable, openTeacherPicker, closeTeacherPicker, cancelTeacherPicker, addCatalogTeacher, weekDays, newTeacher, editingTeacherId, teacherNameInput, vacationEditorId, vacationForm, activeYear, vacationMonth, vacationMonthTitle, vacationCalendarDays, availableRooms, saveTeacher, editTeacher, resetTeacherForm, deleteTeacher, openVacationEditor, closeVacationEditor, saveVacation, deleteVacation, selectVacationDate, previousVacationMonth, nextVacationMonth, teacherVacations, getRoomName, formatWorkingDays, workload, workloadDate, workloadWeek, workloadWeekEnd, selectWorkloadWeek, workloadStatus, formatDate, errorMessage };
    }
}).component('searchable-select', SearchableSelect).component('date-field', DateField).mount('#app');
