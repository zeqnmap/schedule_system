const { createApp, ref, computed, watch, onMounted, nextTick } = Vue;

const catalogDefaults = {
    groups: { number: null, course: 1, has_saturday: false, weekly_hours: 30, semester_weeks: 20,
        curator_teacher_id: null, curator_room_name: null },
    teachers: { name: '', room_id: null, max_hours_per_week: 30, working_days: '1,2,3,4,5', is_active: true },
    rooms: { name: '', max_simultaneous_groups: 1 },
    subjects: { name: '' },
};

createApp({
    render: window.elunaviRenders["college_catalog.html"],
    setup() {
        const kind = ref('groups'), catalog = ref({}), search = ref('');
        const editingId = ref(null), form = ref(null);
        const busy = ref(false), loading = ref(true), error = ref(''), message = ref('');
        const editor = ref(null), feedback = ref(null);
        let formTrigger = null;
        const weekDays = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];

        const section = computed(() => catalogSections.find(item => item.key === kind.value));
        const visible = computed(() => searchCatalog(section.value, catalog.value[kind.value] || [], search.value));

        async function reload() {
            loading.value = true;
            try {
                catalog.value = await loadCatalog();
            } catch (reason) {
                error.value = reason.message;
            } finally {
                loading.value = false;
            }
        }

        async function openForm(item, event) {
            formTrigger = event.currentTarget;
            editingId.value = item?.id ?? null;
            form.value = { ...catalogDefaults[kind.value], ...item };
            if (kind.value === 'teachers') {
                form.value.working_days = String(form.value.working_days ?? '').split(',').filter(Boolean).map(Number);
            }
            error.value = '';
            message.value = '';
            await nextTick();
            editor.value?.querySelector('input')?.focus();
        }

        function resetForm() {
            editingId.value = null;
            form.value = null;
        }

        async function closeForm() {
            resetForm();
            error.value = '';
            await nextTick();
            formTrigger?.focus();
        }

        async function save() {
            if (busy.value) return;
            const resource = kind.value, id = editingId.value;
            const data = { ...form.value };
            if (typeof data.name === 'string') {
                data.name = data.name.trim();
                if (!data.name) { error.value = 'Заполните название или имя.'; return; }
            }
            if (resource !== 'teachers' && catalog.value[resource].some(item =>
                item.id !== id && (resource === 'groups' ? item.number === data.number : item.name === data.name)
            )) {
                error.value = 'Такая запись уже есть в базе колледжа.';
                return;
            }
            if (resource === 'teachers') data.working_days = data.working_days.join(',');
            const endpoint = id ? `/${resource}/${id}` : `/${resource}/${resource === 'groups' ? '?create_term=false' : ''}`;
            busy.value = true;
            error.value = '';
            message.value = '';
            try {
                await catalogRequest(endpoint, id ? 'PUT' : 'POST', data);
                resetForm();
                message.value = id ? 'Изменения сохранены.' : 'Запись добавлена в базу колледжа.';
                await reload();
            } catch (reason) {
                error.value = reason.message;
            } finally {
                busy.value = false;
                await nextTick();
                if (error.value) feedback.value?.focus();
            }
        }

        async function remove(item) {
            if (busy.value || !confirm(`Удалить «${section.value.name(item)}» из базы колледжа?`)) return;
            busy.value = true;
            error.value = '';
            message.value = '';
            try {
                await catalogRequest(`/${kind.value}/${item.id}`, 'DELETE');
                if (editingId.value === item.id) resetForm();
                message.value = 'Запись удалена из базы колледжа.';
                await reload();
            } catch (reason) {
                error.value = reason.message;
            } finally {
                busy.value = false;
                await nextTick();
                if (error.value) feedback.value?.focus();
            }
        }

        watch(kind, () => {
            resetForm();
            search.value = '';
            error.value = '';
            message.value = '';
        });
        onMounted(reload);
        return { kind, catalog, catalogSections, section, visible, search, loading, busy, error, message, feedback, editor, form, editingId,
            weekDays, openForm, closeForm, save, remove };
    },
}).mount('#app');
