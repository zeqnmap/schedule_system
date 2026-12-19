const { createApp, ref, computed, onMounted, watch } = Vue;
createApp({ render: window.elunaviRenders["progress.html"], setup() {
    const groups = ref([]), terms = ref([]), selectedGroupId = ref(null), selectedTermId = ref(null), progressList = ref([]);
    const activeYear = ref(null), loading = ref(true), errorMessage = ref('');
    let progressRequest = 0;
    const now = new Date();
    const asOf = ref(`${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`);
    const progressPercent = (hours, total) => total > 0 ? Math.min(100, Math.max(0, hours / total * 100)) : 0;
    const fetchProgress = async () => {
        const request = ++progressRequest;
        if (!activeYear.value) { progressList.value = []; return; }
        errorMessage.value = '';
        const params = new URLSearchParams({ academic_year_id: activeYear.value.id });
        if (asOf.value) params.set('as_of', asOf.value);
        if (selectedGroupId.value) params.set('group_id', selectedGroupId.value);
        if (selectedTermId.value) params.set('term_id', selectedTermId.value);
        try {
            const response = await fetch(`/plans-progress/?${params}`);
            if (!response.ok) throw new Error('Не удалось загрузить часы.');
            const items = await response.json();
            if (request === progressRequest) progressList.value = items;
        } catch (error) {
            if (request === progressRequest) {
                progressList.value = [];
                errorMessage.value = error.message;
            }
        }
    };
    const availableTerms = computed(() => selectedGroupId.value ? terms.value.filter(term => Number(term.group_id) === Number(selectedGroupId.value)) : []);
    watch(selectedGroupId, () => { selectedTermId.value = null; }, { flush: 'sync' });
    watch([selectedGroupId, selectedTermId, asOf], fetchProgress);
    onMounted(async () => {
        try {
            const [year, groupResponse] = await Promise.all([fetchActiveAcademicYear(), fetch('/groups/')]);
            activeYear.value = year;
            if (groupResponse.ok) groups.value = await groupResponse.json();
            if (!year) return;
            const response = await fetch(`/group-terms/?academic_year_id=${year.id}`);
            if (!response.ok) throw new Error('Не удалось загрузить семестры.');
            terms.value = await response.json();
            await fetchProgress();
        } catch (error) {
            errorMessage.value = error.message;
        } finally {
            loading.value = false;
        }
    });
    return { activeYear, loading, errorMessage, groups, availableTerms, selectedGroupId, selectedTermId, progressList, asOf, progressPercent };
} }).component('searchable-select', SearchableSelect).component('date-field', DateField).mount('#app');
