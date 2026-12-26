const { createApp, ref } = Vue;

createApp({
    render: window.elunaviRenders["index.html"],
    setup() {
        const errorMessage = ref('');
        const modalMode = ref(null);
        const activeCardId = ref(null);

        const calendar = useScheduleCalendar({
            errorMessage,
            closeLesson: () => { modalMode.value = null; },
        });
        const curatorHours = useScheduleCuratorHours({ ...calendar, activeCardId, errorMessage });
        const grid = useScheduleGrid({
            ...calendar, curatorHourAt: curatorHours.curatorHourAt, hiddenCuratorHourAt: curatorHours.hiddenCuratorHourAt,
        });
        const lessonEditor = useScheduleLessonEditor({
            ...calendar, visibleSlotCount: grid.visibleSlotCount, modalMode, activeCardId, errorMessage,
            curatorHourAt: curatorHours.curatorHourAt,
        });
        const scheduleExports = useScheduleExports({ ...calendar, visibleSlotCount: grid.visibleSlotCount, errorMessage });

        return {
            ...calendar,
            ...curatorHours,
            ...grid,
            ...lessonEditor,
            ...scheduleExports,
            activeCardId,
            errorMessage,
        };
    },
}).component('searchable-select', SearchableSelect).component('date-field', DateField).mount('#app');
