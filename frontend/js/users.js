const { createApp, ref, computed, onMounted, nextTick } = Vue;

createApp({ render: window.elunaviRenders["users.html"],
    setup() {
        const license = ref(null), licenseToken = ref(''), licenseError = ref(''), savingLicense = ref(false);
        const installationInput = ref(null), copyNotice = ref(''), licenseNotice = ref('');
        const canCopy = Boolean(navigator.clipboard?.writeText);
        const licenseLabel = computed(() => ({
            active: 'Активна', missing: 'Не активирована', expired: 'Срок истёк',
            invalid: 'Недействительна', clock_error: 'Проверьте системное время сервера'
        })[license.value?.status]);
        const licenseExpiry = computed(() => new Date(license.value.expires * 1000).toISOString().replace('T', ' ').slice(0, 16));
        const users = ref([]), error = ref(''), currentUserId = ref(null);
        const form = ref({ login: '', password: '', role: 'user' });
        const showCreatePassword = ref(false);
        const passwordUser = ref(null), newPassword = ref(''), showNewPassword = ref(false);
        const savingPassword = ref(false), passwordPanel = ref(null);
        const activeCount = computed(() => users.value.filter(user => user.is_active).length);
        const adminCount = computed(() => users.value.filter(user => user.role === 'admin').length);
        const request = async (url, options = {}) => {
            const response = await fetch(url, options);
            if (!response.ok) {
                const body = await response.json().catch(() => ({}));
                throw new Error(typeof body.detail === 'string' ? body.detail : 'Операция не выполнена. Проверьте введённые данные.');
            }
            return response.json();
        };
        const loadLicense = async () => {
            try { license.value = await request('/license/'); }
            catch (err) { licenseError.value = err.message; }
        };
        const activateLicense = async () => {
            if (savingLicense.value || !licenseToken.value.trim()) return;
            savingLicense.value = true;
            licenseError.value = '';
            licenseNotice.value = '';
            try {
                license.value = await request('/license/', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ token: licenseToken.value })
                });
                licenseToken.value = '';
                licenseNotice.value = 'Лицензия сохранена.';
            } catch (err) { licenseError.value = err.message; }
            finally { savingLicense.value = false; }
        };
        const copyInstallation = async () => {
            if (canCopy) {
                try {
                    await navigator.clipboard.writeText(license.value.installation);
                    copyNotice.value = 'Код установки скопирован.';
                    return;
                } catch { /* Clipboard permissions vary on local installations. */ }
            }
            installationInput.value?.focus();
            installationInput.value?.select();
            copyNotice.value = 'Код выделен. Скопируйте его с клавиатуры или через меню.';
        };
        const load = async () => { error.value = ''; try { users.value = await request('/users/'); } catch (err) { error.value = err.message; } };
        const update = async (user, payload) => {
            error.value = '';
            try {
                Object.assign(user, await request(`/users/${user.id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }));
                return true;
            } catch (err) {
                error.value = err.message;
                return false;
            }
        };
        const createUser = async () => { error.value = ''; try { await request('/users/', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(form.value) }); form.value = { login: '', password: '', role: 'user' }; showCreatePassword.value = false; await load(); } catch (err) { error.value = err.message; } };
        const toggleActive = user => update(user, { is_active: !user.is_active });
        const closePasswordForm = () => {
            passwordUser.value = null;
            newPassword.value = '';
            showNewPassword.value = false;
        };
        const resetPassword = async user => {
            if (savingPassword.value) return;
            closePasswordForm();
            passwordUser.value = user;
            await nextTick();
            passwordPanel.value?.querySelector('input').focus();
        };
        const savePassword = async () => {
            if (savingPassword.value || !passwordUser.value) return;
            savingPassword.value = true;
            showNewPassword.value = false;
            try {
                if (await update(passwordUser.value, { password: newPassword.value })) closePasswordForm();
            } finally {
                savingPassword.value = false;
            }
        };
        const removeUser = async user => { if (!confirm(`Удалить аккаунт «${user.login}»?`)) return; try { await request(`/users/${user.id}`, { method: 'DELETE' }); await load(); } catch (err) { error.value = err.message; } };
        const logout = async () => { await fetch('/auth/logout', { method: 'POST' }); location.replace('/login.html'); };
        onMounted(async () => { const response = await fetch('/auth/me'); if (response.ok) currentUserId.value = (await response.json()).id; await Promise.all([load(), loadLicense()]); });
        const roleLabel = role => ({ owner: 'Владелец', admin: 'Администратор', user: 'Рядовой' }[role] || 'Рядовой');
        const roleDescription = role => ({ owner: 'Полный доступ, включая управление учётными записями', admin: 'Полный доступ к расписанию и данным без управления учётными записями', user: 'Только просмотр расписания' }[role] || 'Только просмотр расписания');
        const changeRole = (user, event) => update(user, { role: event.target.value });
        return { license, licenseToken, licenseError, savingLicense, licenseLabel, licenseExpiry, activateLicense,
            installationInput, copyNotice, licenseNotice, canCopy, copyInstallation,
            users, error, form, currentUserId, activeCount, adminCount, load, createUser, toggleActive, resetPassword, removeUser, logout, roleLabel, roleDescription, changeRole,
            showCreatePassword, passwordUser, newPassword, showNewPassword, savingPassword, passwordPanel, closePasswordForm, savePassword };
    }
}).mount('#app');
