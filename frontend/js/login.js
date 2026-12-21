const loginForm = document.getElementById('login-form');
const verificationCode = loginForm.elements.namedItem('code');
const loginError = document.getElementById('error');
const loginButton = loginForm.querySelector('button[type="submit"]');
const passwordField = loginForm.elements.namedItem('password');
const passwordToggle = document.getElementById('toggle-password');
const passwordSlash = passwordToggle.querySelector('[data-password-slash]');

passwordToggle.addEventListener('click', () => {
    const show = passwordField.type === 'password';
    const label = show ? 'Скрыть пароль' : 'Показать пароль';
    passwordField.type = show ? 'text' : 'password';
    passwordToggle.setAttribute('aria-label', label);
    passwordToggle.title = label;
    passwordSlash.classList.toggle('hidden', !show);
});

function hideVerification() {
    verificationCode.hidden = true;
    verificationCode.disabled = true;
    verificationCode.required = false;
    verificationCode.value = '';
}

loginForm.addEventListener('input', event => {
    if (event.target.name === 'login' || event.target.name === 'password') {
        hideVerification();
        loginError.classList.add('hidden');
    }
});

loginForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (loginButton.disabled) return;

    const fields = new FormData(loginForm);
    const login = fields.get('login');
    const password = fields.get('password');
    const code = fields.get('code') || null;
    loginButton.disabled = true;
    loginError.classList.add('hidden');
    try {
        const response = await fetch('/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ login, password, code })
        });
        if (response.ok) {
            location.replace('/');
            return;
        }
        if (response.status === 401 && response.headers.get('X-Login-Step') === 'verification') {
            if (loginForm.elements.login.value === login && loginForm.elements.password.value === password) {
                verificationCode.hidden = false;
                verificationCode.disabled = false;
                verificationCode.required = true;
                verificationCode.focus();
            }
            return;
        }
        const data = await response.json().catch(() => ({}));
        loginError.textContent = data.detail || `Ошибка входа (${response.status})`;
    } catch (requestError) {
        loginError.textContent = 'Не удалось связаться с сервером. Проверьте, что Docker запущен.';
    } finally {
        loginButton.disabled = false;
    }
    loginError.classList.remove('hidden');
});
