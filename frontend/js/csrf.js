(() => {
    const originalFetch = window.fetch.bind(window);
    let tokenRequest = null;

    function getToken() {
        if (!tokenRequest) {
            tokenRequest = originalFetch('/auth/csrf', { credentials: 'same-origin', cache: 'no-store' })
                .then(response => {
                    if (!response.ok) throw new Error('Не удалось получить CSRF-токен');
                    return response.json();
                })
                .then(data => data.token)
                .finally(() => { tokenRequest = null; });
        }
        return tokenRequest;
    }

    window.fetch = async (input, init = {}) => {
        const request = new Request(input, init);
        const target = new URL(request.url, location.href);
        if (target.origin !== location.origin || ['GET', 'HEAD', 'OPTIONS'].includes(request.method)) {
            return originalFetch(input, init);
        }
        const headers = new Headers(request.headers);
        headers.set('X-CSRF-Token', await getToken());
        return originalFetch(request, { headers });
    };
})();
