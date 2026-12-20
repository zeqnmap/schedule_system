function useScheduleGeneration({
    groups, terms, selectedAcademicYearId, errorMessage,
}) {
    const { ref, computed, watch, nextTick } = Vue;

    const isGenerating = ref(false);
    const recoveringGeneration = ref(false);
    const generationScope = ref(null);
    const generationSettings = ref([]);
    const generationProgress = ref(0), generationCompleted = ref(0), generationTotal = ref(0), generationNotice = ref(null), generationPreflight = ref(null), preflightLoading = ref(false);
    const generationJobId = ref(null), cancellationPending = ref(false), cancellationError = ref('');
    watch(isGenerating, active => document.body.classList.toggle('generation-active', active));
    watch(() => Boolean(generationScope.value || isGenerating.value), locked => {
        document.documentElement.classList.toggle('generation-scroll-locked', locked);
    });
    watch(generationScope, async (scope, previous) => {
        await nextTick();
        if (scope && !previous) document.getElementById('generation-dialog-title')?.focus();
        if (!scope) document.getElementById('open-generation-dialog')?.focus();
    });
    let generationPreflightRequestId = 0;

    const generationTerms = computed(() => [...new Set(terms.value.filter(term => !term.is_locked).map(term => term.term_number))].sort((a, b) => a - b));
    const generationDates = ref({ start: '', end: '' });
    const generationGroupMode = ref('all');
    const generationGroupIds = ref([]);
    const generationGroupSearch = ref('');
    const matchingGenerationGroups = computed(() => generationSettings.value.filter(group =>
        String(group.number).includes(generationGroupSearch.value.trim())
    ));
    const scopedGenerationSettings = computed(() => generationGroupMode.value === 'all'
        ? generationSettings.value
        : generationSettings.value.filter(group => generationGroupIds.value.includes(group.group_id))
    );
    const eligibleGenerationSettings = computed(() => {
        const eligible = generationPreflight.value?.eligible_group_ids;
        return Array.isArray(eligible)
            ? scopedGenerationSettings.value.filter(group => eligible.includes(group.group_id))
            : scopedGenerationSettings.value;
    });
    const generationGroupLabel = computed(() => {
        if (generationGroupMode.value === 'all') return 'Все группы';
        const numbers = scopedGenerationSettings.value.map(group => group.number);
        if (numbers.length === 1) return `Группа ${numbers[0]}`;
        if (numbers.length <= 4) return numbers.length ? `Группы ${numbers.join(', ')}` : 'Выберите группы';
        return `Выбрано групп: ${numbers.length}`;
    });
    const generationLabel = scope => {
        if (scope === 'range') return 'По датам';
        return scope === 'all' ? 'Все открытые семестры' : `Семестр ${scope}`;
    };
    const generationQuery = scope => {
        const params = new URLSearchParams();
        if (scope !== 'all' && scope !== 'range') params.set('term_number', scope);
        if (selectedAcademicYearId.value) params.set('academic_year_id', selectedAcademicYearId.value);
        if (scope === 'range') {
            params.set('start_date', generationDates.value.start);
            params.set('end_date', generationDates.value.end);
        }
        if (generationGroupMode.value === 'selected') {
            for (const groupId of generationGroupIds.value) params.append('group_ids', groupId);
        }
        return params.size ? `?${params}` : '';
    };
    const openGenerationDialog = () => {
        const eligibleGroups = new Set(terms.value.filter(term => !term.is_locked && term.is_active !== false).map(term => term.group_id));
        generationSettings.value = groups.value
            .filter(group => eligibleGroups.has(group.id))
            .map(group => ({ group_id: group.id, number: group.number, weekly_hours: group.weekly_hours ?? 30, has_saturday: Boolean(group.has_saturday) }))
            .sort((a, b) => Number(a.number) - Number(b.number));
        errorMessage.value = '';
        generationNotice.value = null;
        generationDates.value = { start: '', end: '' };
        generationGroupMode.value = 'all';
        generationGroupIds.value = [];
        generationGroupSearch.value = '';
        generationScope.value = 'all';
        loadGenerationPreflight();
    };
    const loadGenerationPreflight = async () => {
        const requestId = ++generationPreflightRequestId;
        const scope = generationScope.value;
        const isCurrent = () => requestId === generationPreflightRequestId && generationScope.value === scope;
        generationPreflight.value = null;
        errorMessage.value = '';
        if (scope === 'range') {
            const { start, end } = generationDates.value;
            if (!start || !end || start > end) {
                preflightLoading.value = false;
                if (start && end) errorMessage.value = 'Дата «По» должна быть не раньше даты «С».';
                return;
            }
        }
        if (generationGroupMode.value === 'selected' && !generationGroupIds.value.length) {
            preflightLoading.value = false;
            return;
        }
        preflightLoading.value = true;
        const query = generationQuery(scope);
        try {
            const response = await fetch(`/generate_schedule/preflight${query}`);
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.detail || 'Не удалось проверить данные');
            if (isCurrent()) generationPreflight.value = data;
        } catch (error) {
            if (isCurrent()) errorMessage.value = error.message || 'Не удалось проверить данные';
        } finally {
            if (isCurrent()) preflightLoading.value = false;
        }
    };
    const selectGenerationScope = scope => { generationScope.value = scope; loadGenerationPreflight(); };
    const setGenerationDate = (field, value) => {
        generationDates.value[field] = value;
        loadGenerationPreflight();
    };
    const setGenerationGroupMode = mode => {
        generationGroupMode.value = mode;
        loadGenerationPreflight();
    };
    const toggleGenerationGroup = (groupId, selected) => {
        generationGroupIds.value = selected
            ? [...generationGroupIds.value, groupId]
            : generationGroupIds.value.filter(id => id !== groupId);
        loadGenerationPreflight();
    };
    const parseGenerationResult = message => {
        const [summary, details = ''] = String(message || '').split(/\n\nНЕДОСТАВЛЕННЫЕ ЧАСЫ[^:]*:\n/);
        const shortages = details.split('\n').map(item => item.trim()).filter(Boolean).map(item => {
            const match = item.match(/^Гр\.\s*(.+?),\s*(.+?):\s*не доставлено\s+(\d+)\s*ч\.?$/i);
            return match ? { group: match[1], subject: match[2], hours: Number(match[3]) } : { group: '', subject: item, hours: null };
        });
        return { summary: summary.trim(), shortages };
    };
    const cancelGeneration = async () => {
        if (!generationJobId.value || cancellationPending.value) return;
        const id = generationJobId.value;
        cancellationPending.value = true;
        cancellationError.value = '';
        try {
            const response = await fetch(`/generation-jobs/${id}/cancel`, { method: 'POST' });
            if (!response.ok) {
                const data = await response.json().catch(() => ({}));
                throw new Error(data.detail || 'Не удалось отменить расчёт.');
            }
        } catch (error) {
            if (generationJobId.value === id) {
                cancellationError.value = error.message || 'Не удалось отменить расчёт.';
                cancellationPending.value = false;
            }
        }
    };
    const readGenerationResult = async response => {
        const jobId = Number(response.headers?.get('X-Generation-Job-Id'));
        if (jobId > 0) generationJobId.value = jobId;
        if (!response.body) return null;

        const reader = response.body.getReader(), decoder = new TextDecoder();
        let buffer = '', result = null;
        const handleLine = line => {
            if (!line.trim()) return;
            const update = JSON.parse(line);
            if (update.type === 'job') generationJobId.value = update.job_id;
            else if (update.type === 'progress') {
                generationCompleted.value = update.completed;
                generationTotal.value = update.total;
                generationProgress.value = update.total ? Math.min(99, Math.round(update.completed / update.total * 100)) : 0;
            } else if (update.type === 'result') result = update;
        };
        try {
            while (true) {
                const { value, done } = await reader.read();
                buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
                const lines = buffer.split('\n');
                buffer = lines.pop();
                lines.forEach(handleLine);
                if (done) break;
            }
            if (buffer) handleLine(buffer);
        } catch {
            // A broken stream can leave the job running or lose its final event.
        }
        return result;
    };
    const recoverGenerationResult = async jobId => {
        recoveringGeneration.value = true;
        let unavailable = 0;
        while (unavailable < 6) {
            try {
                const response = await fetch(`/generation-jobs/${jobId}`, {
                    cache: 'no-store', signal: AbortSignal.timeout(5000),
                });
                if ([401, 403, 404].includes(response.status)) break;
                if (!response.ok) throw new Error('Статус задания недоступен');
                const job = await response.json();
                if (['completed', 'failed', 'cancelled', 'interrupted'].includes(job.status)) {
                    return { ok: job.status === 'completed', cancelled: job.status === 'cancelled', message: job.message };
                }
                if (!['queued', 'running'].includes(job.status)) break;
                unavailable = 0;
            } catch {
                unavailable++;
            }
            if (unavailable < 6) await new Promise(resolve => setTimeout(resolve, 1500));
        }
        throw new Error(`Не удалось подтвердить результат генерации №${jobId}. Проверьте расписание перед повторным запуском.`);
    };
    const startGenerationStream = async (url, options) => {
        try {
            return await fetch(url, options);
        } catch {
            throw new Error('Не удалось получить подтверждение запуска. Проверьте расписание перед повторным запуском.');
        }
    };
    const generateScheduleAll = async (force = false) => {
        if (preflightLoading.value || isGenerating.value || !(force ? generationPreflight.value?.can_force : generationPreflight.value?.ready)) return;
        const scope = generationScope.value || 'all';
        const byDate = scope === 'range';
        if (!byDate && eligibleGenerationSettings.value.some(group => !Number.isInteger(Number(group.weekly_hours)) || Number(group.weekly_hours) < 1 || Number(group.weekly_hours) > 72)) {
            errorMessage.value = 'Норма каждой группы должна быть от 1 до 72 часов.';
            return;
        }
        const dates = generationDates.value;
        const confirmation = byDate
            ? `Сгенерировать расписание с ${formatDate(dates.start)} по ${formatDate(dates.end)} включительно? Будут заменены автоматически созданные занятия на открытых датах диапазона.`
            : `Сгенерировать расписание: ${generationLabel(scope)}?\nИзменения затронут только выбранные открытые семестры.`;
        const warning = force ? '\nСеместры и предметы с проблемами будут пропущены. Их занятия сохранятся.' : '';
        if (!confirm(`${confirmation}\n${generationGroupLabel.value}.${warning}`)) return;
        isGenerating.value = true; errorMessage.value = '';
        generationProgress.value = 0; generationCompleted.value = 0; generationTotal.value = 0;
        generationJobId.value = null; cancellationPending.value = false; cancellationError.value = '';
        const yearId = selectedAcademicYearId.value;
        const query = generationQuery(scope);
        const forceQuery = force ? `${query ? '&' : '?'}force=true` : '';
        const options = { method: 'POST' };
        if (!byDate) {
            options.headers = { 'Content-Type': 'application/json' };
            options.body = JSON.stringify(eligibleGenerationSettings.value.map(group => ({
                group_id: group.group_id, weekly_hours: Number(group.weekly_hours), has_saturday: group.has_saturday,
            })));
        }
        try {
            const res = await startGenerationStream(`/generate_schedule/stream${query}${forceQuery}`, options);
            if (!res.ok) {
                const failure = await res.json().catch(() => ({}));
                throw new Error(failure.detail || 'Не удалось запустить генерацию');
            }
            let result = await readGenerationResult(res);
            if (!result) {
                if (!generationJobId.value) {
                    throw new Error('Связь прервалась до получения номера задания. Проверьте расписание перед повторным запуском.');
                }
                result = await recoverGenerationResult(generationJobId.value);
            }
            if (result.cancelled) {
                generationScope.value = null;
                generationNotice.value = { ...parseGenerationResult(result.message), cancelled: true };
                return;
            }
            if (!result.ok) throw new Error(result.message || 'Ошибка генерации расписания');
            generationProgress.value = 100;
            generationScope.value = null;
            generationNotice.value = { ...parseGenerationResult(result.message), byDate, partial: force };
            if (!byDate && yearId === selectedAcademicYearId.value) {
                try {
                    const response = await fetch(`/groups/?academic_year_id=${yearId}`);
                    if (!response.ok) throw new Error('Не удалось обновить настройки групп');
                    const updatedGroups = await response.json();
                    if (yearId === selectedAcademicYearId.value) groups.value = updatedGroups;
                } catch {
                    errorMessage.value = 'Расписание сохранено. Не удалось обновить настройки групп. Перезагрузите страницу.';
                }
            }
        } catch (e) { errorMessage.value = e.message || 'Ошибка связи с сервером.'; }
        finally {
            isGenerating.value = false;
            recoveringGeneration.value = false;
            generationJobId.value = null;
            cancellationPending.value = false;
        }
    };

    return {
        isGenerating, recoveringGeneration, generationProgress, generationCompleted, generationTotal, generationNotice,
        generationPreflight, preflightLoading, generationJobId, cancellationPending,
        cancellationError, cancelGeneration, generationScope, eligibleGenerationSettings,
        generationGroupMode, generationGroupIds, generationGroupSearch, matchingGenerationGroups,
        generationGroupLabel, setGenerationGroupMode, toggleGenerationGroup, generationTerms,
        generationDates, setGenerationDate, generationLabel, openGenerationDialog,
        selectGenerationScope, generateScheduleAll,
    };
}
