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
        const lessonEditor = useScheduleLessonEditor({
            ...calendar, modalMode, activeCardId, curatorHourAt: curatorHours.curatorHourAt,
        });
        const generation = useScheduleGeneration({ ...calendar, errorMessage });
        const scheduleExports = useScheduleExports({ ...calendar, errorMessage });

        return {
            ...calendar,
            ...curatorHours,
            ...lessonEditor,
            ...generation,
            ...scheduleExports,
            activeCardId,
            errorMessage,
        };
    },
}).component('searchable-select', SearchableSelect).mount('#app');
