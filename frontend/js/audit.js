const { createApp, ref, computed, nextTick, onMounted, onUnmounted } = Vue;

createApp({
    render: window.elunaviRenders['audit.html'],
    setup() {
        const password = ref(''), rows = ref(null), busy = ref(false), error = ref('');
        const nextBeforeId = ref(null), cursors = ref([null]);
        const pageStatus = ref(null), passwordInput = ref(null);
        const pageNumber = computed(() => cursors.value.length);
        let token = '';
        let pending;

        function resetAccess() {
            token = '';
            password.value = '';
            rows.value = null;
            nextBeforeId.value = null;
            cursors.value = [null];
        }

        function leavePage() {
            pending?.abort();
            resetAccess();
            error.value = '';
        }

        async function request(url, options) {
            const response = await fetch(url, { cache: 'no-store', ...options });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                if (url.startsWith('/audit-logs?') && [401, 403].includes(response.status)) resetAccess();
                throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось открыть журнал.');
            }
            return data;
        }

        async function run(load) {
            if (busy.value) return;
            pending = new AbortController();
            const { signal } = pending;
            busy.value = true;
            error.value = '';
            try {
                await load(signal);
            } catch (reason) {
                if (!signal.aborted) error.value = reason.message;
            } finally {
                pending = undefined;
                busy.value = false;
                await nextTick();
                if (!signal.aborted && rows.value === null) passwordInput.value?.focus();
            }
        }

        async function showPage(history, signal) {
            const params = new URLSearchParams({ limit: 100 });
            const cursor = history.at(-1);
            if (cursor !== null) params.set('before_id', cursor);
            const result = await request(`/audit-logs?${params}`, { signal, headers: { 'X-Audit-Access': token } });
            if (signal.aborted) return;
            rows.value = result.items;
            nextBeforeId.value = result.next_before_id;
            cursors.value = history;
            await nextTick();
            pageStatus.value?.focus();
        }

        function unlock() {
            return run(async signal => {
                const body = JSON.stringify({ password: password.value });
                password.value = '';
                const result = await request('/audit-logs/unlock', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body, signal,
                });
                if (signal.aborted) return;
                token = result.token;
                await showPage([null], signal);
            });
        }

        function previousPage() {
            if (pageNumber.value > 1) return run(signal => showPage(cursors.value.slice(0, -1), signal));
        }

        function nextPage() {
            if (nextBeforeId.value !== null) return run(signal => showPage([...cursors.value, nextBeforeId.value], signal));
        }

        onMounted(() => window.addEventListener('pagehide', leavePage));
        onUnmounted(() => {
            window.removeEventListener('pagehide', leavePage);
            leavePage();
        });

        return { password, rows, busy, error, pageNumber, nextBeforeId, pageStatus, passwordInput,
            unlock, previousPage, nextPage, formatDateTime };
    },
}).mount('#app');
