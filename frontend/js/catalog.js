const catalogSections = [
    { key: 'groups', label: 'Группы', name: item => `Группа ${item.number}`,
        detail: item => `${item.course} курс · ${item.weekly_hours} ч/нед. · ${item.has_saturday ? 'с субботой' : 'без субботы'}` },
    { key: 'teachers', label: 'Преподаватели', name: item => item.name,
        detail: item => [item.room_name && `Каб. ${item.room_name}`, `${item.max_hours_per_week} ч/нед.`].filter(Boolean).join(' · ') },
    { key: 'rooms', label: 'Кабинеты', name: item => item.name,
        detail: item => `Одновременно групп: ${item.max_simultaneous_groups}` },
    { key: 'subjects', label: 'Дисциплины', name: item => item.name, detail: () => '' },
];

async function loadCatalog(academicYearId) {
    const suffix = academicYearId == null ? '' : `?academic_year_id=${academicYearId}`;
    const pairs = await Promise.all(catalogSections.map(async section => {
        const response = await fetch(`/${section.key}/${suffix}`);
        if (!response.ok) throw new Error(`Не удалось загрузить раздел «${section.label}».`);
        return [section.key, await response.json()];
    }));
    return Object.fromEntries(pairs);
}

async function catalogRequest(path, method, data) {
    const response = await fetch(path, {
        method,
        ...(data && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }),
    });
    if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        const failure = new Error(typeof error.detail === 'string' ? error.detail : 'Не удалось сохранить изменения.');
        failure.status = response.status;
        throw failure;
    }
}

function searchCatalog(section, rows, query) {
    const search = query.trim().toLocaleLowerCase('ru');
    return search ? rows.filter(item => section.name(item).toLocaleLowerCase('ru').includes(search)) : rows;
}
