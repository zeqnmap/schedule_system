const DEFAULT_GRID_SLOTS = 12;
const MAX_GRID_SLOTS = 30;

async function loadDefaultGridSlots() {
    const response = await fetch('/schedule/grid-settings', { cache: 'no-store' });
    if (!response.ok) throw new Error('Не удалось загрузить настройку сетки.');
    const settings = await response.json();
    return settings.default_slots ?? DEFAULT_GRID_SLOTS;
}

function useScheduleGrid({
    selectedAcademicYearId, selectedGroupId, selectedTermId, selectedWeek,
    schedule, curatorHours, showSaturday, curatorHourAt, hiddenCuratorHourAt,
}) {
    const { computed, onMounted, ref, watch } = Vue;
    const defaultSlots = ref(DEFAULT_GRID_SLOTS);
    const extraThroughSlot = ref(0);
    const storageKey = computed(() => {
        const scope = [selectedAcademicYearId.value, selectedGroupId.value, selectedTermId.value, selectedWeek.value];
        return scope.every(Boolean) ? `elunavi-grid-slots:${scope.join(':')}` : null;
    });

    watch(storageKey, key => {
        extraThroughSlot.value = 0;
        if (!key) return;
        try {
            const slots = Number(localStorage.getItem(key));
            if (Number.isInteger(slots) && slots > 0 && slots <= MAX_GRID_SLOTS) extraThroughSlot.value = slots;
        } catch {
            // Browser storage may be unavailable in private sessions.
        }
    }, { immediate: true, flush: 'sync' });

    const visibleSlotCount = computed(() => {
        let lastSlot = Math.max(defaultSlots.value, extraThroughSlot.value);
        for (const lesson of schedule.value) lastSlot = Math.max(lastSlot, lesson.time_slot);
        if (storageKey.value) {
            for (const hour of curatorHours.value) {
                if (hour.day_of_week === 6 && !showSaturday.value) continue;
                const lastHourSlot = hour.time_slot + hour.duration - 1;
                if (lastHourSlot > lastSlot && (curatorHourAt(hour.day_of_week, lastHourSlot)
                    || hiddenCuratorHourAt(hour.day_of_week, lastHourSlot))) lastSlot = lastHourSlot;
            }
        }
        return Math.min(lastSlot, MAX_GRID_SLOTS);
    });
    const canAddGridSlot = computed(() => Boolean(storageKey.value) && visibleSlotCount.value < MAX_GRID_SLOTS);
    const addGridSlot = () => {
        if (!canAddGridSlot.value) return;
        extraThroughSlot.value = visibleSlotCount.value + 1;
        try {
            localStorage.setItem(storageKey.value, String(extraThroughSlot.value));
        } catch {
            // The added slot still works until the user leaves this grid.
        }
    };

    onMounted(async () => {
        try {
            defaultSlots.value = await loadDefaultGridSlots();
        } catch {
            // Keep the calendar usable with its standard size if settings fail to load.
        }
    });
    return { visibleSlotCount, maxGridSlots: MAX_GRID_SLOTS, canAddGridSlot, addGridSlot };
}
