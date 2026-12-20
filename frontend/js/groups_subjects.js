const { createApp, ref, reactive, computed, onMounted, onUnmounted, nextTick } = Vue;

const directoryHeadings = {
    groups: 'Учебные группы',
    rooms: 'Аудиторный фонд',
    subjects: 'Каталог дисциплин',
};

const panels = Object.entries(directoryHeadings).map(([key, heading]) => ({
    ...catalogSections.find(item => item.key === key),
    heading,
}));

createApp({
    render: window.elunaviRenders["groups_subjects.html"],
    setup() {
        const year = ref(null), catalog = ref({});
        const search = reactive({}), selectionSearch = ref(''), selected = ref([]);
        const section = ref(null);
        const pickerOpen = ref(false), available = ref([]), loading = ref(true), pickerLoading = ref(false);
        const busy = ref(false), error = ref(''), pickerError = ref('');
        const pickerSearchInput = ref(null);
        let pickerTrigger = null;
        let yearRequest = 0, pickerRequest = 0;

        const visible = computed(() => Object.fromEntries(panels.map(panel => [
            panel.key, searchCatalog(panel, catalog.value[panel.key] || [], search[panel.key] || ''),
        ])));
        const roomOccupants = computed(() => {
            const occupants = {};
            for (const teacher of catalog.value.teachers || []) {
                if (teacher.room_id != null) occupants[teacher.room_id] ??= teacher.name;
            }
            return occupants;
        });
        const selectedCount = computed(() => selected.value.length);
        const candidates = computed(() => section.value ? searchCatalog(section.value, available.value, selectionSearch.value) : []);

        function closePicker() {
            pickerRequest++;
            const wasOpen = pickerOpen.value;
            pickerOpen.value = false;
            pickerError.value = '';
            selected.value = [];
            selectionSearch.value = '';
            available.value = [];
            if (wasOpen && !busy.value) nextTick(() => pickerTrigger?.focus());
        }

        async function reload() {
            const request = ++yearRequest;
            const id = year.value?.id;
            loading.value = true;
            error.value = '';
            catalog.value = {};
            try {
                const result = id == null ? {} : await loadCatalog(id);
                if (request === yearRequest) catalog.value = result;
            } catch (reason) {
                if (request === yearRequest) error.value = reason.message;
            } finally {
                if (request === yearRequest) loading.value = false;
            }
        }

        async function openPicker(panel, event) {
            const request = ++pickerRequest;
            const sectionKey = panel.key;
            section.value = panel;
            pickerTrigger = event.currentTarget;
            pickerOpen.value = true;
            pickerLoading.value = true;
            pickerError.value = '';
            nextTick(() => pickerSearchInput.value?.focus());
            try {
                const response = await fetch(`/${sectionKey}/`);
                if (!response.ok) throw new Error('Не удалось загрузить базу колледжа.');
                const all = await response.json();
                if (request !== pickerRequest) return;
                const current = new Set((catalog.value[sectionKey] || []).map(item => item.id));
                available.value = all.filter(item => !current.has(item.id));
            } catch (reason) {
                if (request === pickerRequest) pickerError.value = reason.message;
            } finally {
                if (request === pickerRequest) pickerLoading.value = false;
            }
        }

        async function showMutationFailure(reason, yearId, feedback) {
            if (reason.status === 409) {
                await loadActiveYear();
                if (year.value?.id !== yearId) {
                    if (!error.value) error.value = reason.message;
                    return;
                }
            }
            feedback.value = reason.message;
        }

        async function addSelected() {
            if (busy.value || !selectedCount.value || !year.value) return;
            if (selectedCount.value > 500) {
                pickerError.value = 'За один раз можно добавить до 500 записей.';
                return;
            }
            const yearId = year.value.id;
            busy.value = true;
            pickerError.value = '';
            try {
                await catalogRequest(`/academic-years/${yearId}/catalog/${section.value.key}?active_only=true`, 'POST', { ids: selected.value });
                closePicker();
                await reload();
            } catch (reason) {
                await showMutationFailure(reason, yearId, pickerError);
            } finally {
                busy.value = false;
                if (!pickerOpen.value) nextTick(() => pickerTrigger?.focus());
            }
        }

        async function remove(panel, item) {
            if (busy.value || !year.value) return;
            if (!confirm(`Убрать «${panel.name(item)}» из учебного года «${year.value.name}»?`)) return;
            const yearId = year.value.id;
            busy.value = true;
            error.value = '';
            try {
                await catalogRequest(`/academic-years/${yearId}/catalog/${panel.key}/${item.id}?active_only=true`, 'DELETE');
                await reload();
            } catch (reason) {
                await showMutationFailure(reason, yearId, error);
            } finally {
                busy.value = false;
            }
        }

        function keepPickerFocus(event) {
            const controls = [...event.currentTarget.querySelectorAll('button:not(:disabled), input:not(:disabled)')];
            const first = controls[0], last = controls.at(-1);
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last?.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first?.focus();
            }
        }

        async function loadActiveYear() {
            loading.value = true;
            error.value = '';
            try {
                const active = await fetchActiveAcademicYear();
                if (active?.id !== year.value?.id) {
                    closePicker();
                    for (const panel of panels) search[panel.key] = '';
                }
                year.value = active;
                await reload();
            } catch (reason) {
                year.value = null;
                closePicker();
                catalog.value = {};
                error.value = reason.message;
                loading.value = false;
            }
        }

        function restorePage(event) {
            if (event.persisted) loadActiveYear();
        }

        onMounted(() => {
            loadActiveYear();
            window.addEventListener('pageshow', restorePage);
        });
        onUnmounted(() => window.removeEventListener('pageshow', restorePage));

        return { panels, year, section, catalog, search, visible, roomOccupants, loading, busy,
            error, pickerOpen, pickerLoading, pickerError, selectionSearch, selected, selectedCount, candidates,
            pickerSearchInput, openPicker, closePicker, keepPickerFocus, addSelected, remove };
    },
}).mount('#app');
