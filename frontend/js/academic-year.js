async function fetchActiveAcademicYear() {
    const response = await fetch('/academic-years/', { cache: 'no-store' });
    if (!response.ok) throw new Error('Не удалось загрузить учебный год.');
    const years = await response.json();
    return years.find(year => year.is_active) ?? null;
}

async function fetchYearResource(resource, yearId) {
    if (yearId == null) return [];
    const response = await fetch(`/${resource}/?academic_year_id=${yearId}`);
    if (!response.ok) throw new Error('Не удалось загрузить данные учебного года.');
    return response.json();
}
