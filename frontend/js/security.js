(() => {
    const setup = document.getElementById('setup');
    const confirm = document.getElementById('confirm');
    const disable = document.getElementById('disable');
    const status = document.getElementById('status');
    const message = document.getElementById('message');
    const send = async (path, data) => {
        const response = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : 'Не удалось выполнить операцию');
        return body;
    };
    const submit = (form, action) => form.addEventListener('submit', async event => {
        event.preventDefault();
        message.textContent = '';
        const button = form.querySelector('button');
        button.disabled = true;
        try { await action(new FormData(form)); }
        catch (error) { message.textContent = error.message || 'Ошибка соединения'; }
        finally { button.disabled = false; }
    });
    submit(setup, async form => {
        const data = await send('/auth/mfa/setup', { password: form.get('password') });
        setup.reset(); setup.hidden = true; confirm.hidden = false;
        document.getElementById('secret').textContent = data.secret;
    });
    submit(confirm, async form => {
        await send('/auth/mfa/confirm', { code: form.get('code') });
        location.replace('/login.html');
    });
    submit(disable, async form => {
        await send('/auth/mfa/disable', { password: form.get('password'), code: form.get('code') });
        location.replace('/login.html');
    });
    fetch('/auth/mfa/status').then(async response => {
        if (!response.ok) throw new Error('Не удалось проверить состояние защиты');
        const { enabled } = await response.json();
        status.textContent = enabled ? 'Защита включена.' : 'Защита пока не включена.';
        setup.hidden = enabled; disable.hidden = !enabled;
    }).catch(error => { status.textContent = error.message; });
})();
