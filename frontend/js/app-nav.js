(() => {
    for (const [storage, suffix] of [[localStorage, 'theme'], [sessionStorage, 'nav-scroll']]) {
        const oldKey = `edusync-${suffix}`;
        const newKey = `elunavi-${suffix}`;
        const previous = storage.getItem(oldKey);
        if (previous !== null && storage.getItem(newKey) === null) storage.setItem(newKey, previous);
    }
    const themeKey = 'elunavi-theme';
    const applyTheme = (theme) => {
        document.documentElement.dataset.theme = theme;
        document.body.classList.toggle('dark-theme', theme === 'dark');
    };
    const savedTheme = localStorage.getItem(themeKey);
    applyTheme(savedTheme === 'dark' ? 'dark' : 'light');
    const bindThemeToggles = () => document.querySelectorAll('[data-theme-toggle]').forEach((toggle) => {
        toggle.setAttribute('aria-pressed', document.body.classList.contains('dark-theme') ? 'true' : 'false');
        toggle.onclick = () => {
            const theme = document.body.classList.contains('dark-theme') ? 'light' : 'dark';
            localStorage.setItem(themeKey, theme);
            applyTheme(theme);
            bindThemeToggles();
        };
    });
    const nav = document.querySelector('nav');
    if (!nav) {
        bindThemeToggles();
        return;
    }

    nav.className = 'site-nav';
    nav.setAttribute('aria-label', 'Основная навигация');

    const current = location.pathname.split('/').pop() || 'index.html';
    const sections = {
        'catalog_import.html': 'groups_subjects.html',
        'college_catalog.html': 'algorithm_settings.html',
        'vedomost.html': 'algorithm_settings.html',
        'audit.html': 'algorithm_settings.html',
        'semester_schedule.html': 'algorithm_settings.html',
    };
    const currentSection = sections[current] ?? current;
    const pages = [
        ['groups_subjects.html', 'Данные', 'editor'],
        ['academic_years.html', 'Учебные годы', 'editor'],
        ['teachers.html', 'Преподаватели', 'editor'],
        ['admin.html', 'Учебные планы', 'editor'],
        ['progress.html', 'Часы', 'editor'],
        ['algorithm_settings.html', 'Прочее', 'editor'],
        ['users.html', 'Доступы', 'owner'],
        ['index.html', 'Расписание', 'all'],
    ];
    const render = (user = null) => {
        const visible = pages.filter(([, , role]) => (
            role === 'all'
            || (role === 'editor' && ['owner', 'admin'].includes(user?.role))
            || (role === 'owner' && user?.role === 'owner')
        ));
        const links = visible.map(([href, label]) => `<a href="/html/${href}" class="app-nav-link ${href === currentSection ? 'is-active' : ''} ${href === 'index.html' ? 'is-schedule' : ''}">${label}</a>`).join('');
        const userBlock = user ? `<div class="app-user"><span data-user-login></span><button type="button" title="Выйти" aria-label="Выйти" data-logout>↗</button></div>` : '';
        nav.innerHTML = `<div class="app-nav"><div class="app-brand-group"><a class="app-brand" href="/html/index.html" aria-label="elunavi"><span class="app-brand-mark" aria-hidden="true"></span><span class="app-brand-name">elunavi</span></a><button type="button" class="theme-toggle" data-theme-toggle aria-label="Переключить тему" title="Переключить тему"><span class="theme-toggle-icon theme-toggle-sun">☼</span><span class="theme-toggle-track"><span class="theme-toggle-thumb"></span></span><span class="theme-toggle-icon theme-toggle-moon">☾</span></button></div><div class="app-nav-links">${links}${userBlock}</div></div>`;
        const linksContainer = nav.querySelector('.app-nav-links');
        if (user) nav.querySelector('[data-user-login]').textContent = user.login;
        linksContainer.scrollLeft = Number(sessionStorage.getItem('elunavi-nav-scroll') || 0);
        linksContainer.addEventListener('scroll', () => {
            sessionStorage.setItem('elunavi-nav-scroll', String(linksContainer.scrollLeft));
        }, { passive: true });
        bindThemeToggles();
        nav.querySelector('[data-logout]')?.addEventListener('click', async () => { await fetch('/auth/logout', { method: 'POST' }); location.replace('/login.html'); });
    };

    document.body.classList.add('app-with-nav');
    fetch('/auth/me').then(response => response.ok ? response.json() : null).then(render).catch(() => render());
})();
