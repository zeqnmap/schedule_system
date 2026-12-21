const { createApp, ref, computed, onMounted, nextTick } = Vue;

createApp({ render: window.elunaviRenders["users.html"],
    setup() {
        const users = ref([]), error = ref(''), currentUserId = ref(null);
        const form = ref({ login: '', password: '', role: 'user' });
        const showCreatePassword = ref(false);
        const passwordUser = ref(null), newPassword = ref(''), showNewPassword = ref(false);
        const savingPassword = ref(false), passwordPanel = ref(null);
        const activeCount = computed(() => users.value.filter(user => user.is_active).length);
        const adminCount = computed(() => users.value.filter(user => user.role === 'admin').length);
        const request = async (url, options = {}) => {
            const response = await fetch(url, options);
            if (!response.ok) { const body = await response.json().catch(() => ({})); throw new Error(body.detail || 'Операция не выполнена'); }
            return response.json();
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
        onMounted(async () => { const response = await fetch('/auth/me'); if (response.ok) currentUserId.value = (await response.json()).id; await load(); });
        const roleLabel = role => ({ owner: 'Владелец', admin: 'Администратор', user: 'Рядовой' }[role] || 'Рядовой');
        const roleDescription = role => ({ owner: 'Полный доступ, включая управление учётными записями', admin: 'Полный доступ к расписанию и данным без управления учётными записями', user: 'Только просмотр расписания' }[role] || 'Только просмотр расписания');
        const changeRole = (user, event) => update(user, { role: event.target.value });
        return { users, error, form, currentUserId, activeCount, adminCount, load, createUser, toggleActive, resetPassword, removeUser, logout, roleLabel, roleDescription, changeRole,
            showCreatePassword, passwordUser, newPassword, showNewPassword, savingPassword, passwordPanel, closePasswordForm, savePassword };
    }
}).mount('#app');
