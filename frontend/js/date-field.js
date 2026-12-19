function formatDate(value, empty = '—') {
    const parts = /^(\d{4})-(\d{2})-(\d{2})(?:$|T)/.exec(value ?? '');
    return parts ? `${parts[3]}.${parts[2]}.${parts[1]}` : empty;
}

function formatDateTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return '—';
    return date.toLocaleString('ru-RU', {
        day: '2-digit', month: '2-digit', year: 'numeric',
        hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
}

const DateField = {
    inheritAttrs: false,
    props: {
        modelValue: String,
        min: String,
        max: String,
        month: Boolean,
        required: Boolean,
        disabled: Boolean,
    },
    emits: ['update:modelValue', 'change'],
    setup(props, { emit }) {
        const format = value => props.month
            ? (/^\d{4}-\d{2}$/.test(value ?? '') ? value.split('-').reverse().join('.') : '')
            : formatDate(value, '');
        const draft = Vue.ref(format(props.modelValue));
        const textInput = Vue.ref(null);
        const picker = Vue.ref(null);
        let lastEditedValue;

        const parse = value => {
            const text = value.trim();
            const parts = props.month
                ? /^(\d{2})\.?(\d{4})$/.exec(text)
                : /^(\d{2})\.?(\d{2})\.?(\d{4})$/.exec(text);
            if (!parts) return '';
            const iso = parts.slice(1).reverse().join('-');
            if (iso.startsWith('0000-')) return '';
            const fullDate = props.month ? `${iso}-01` : iso;
            const parsed = new Date(`${fullDate}T00:00:00Z`);
            return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === fullDate ? iso : '';
        };
        const value = Vue.computed(() => parse(draft.value));
        const validationMessage = Vue.computed(() => {
            if (!draft.value.trim()) return props.required ? 'Укажите дату.' : '';
            if (!value.value) return props.month ? 'Введите месяц в формате ММ.ГГГГ.' : 'Введите дату в формате ДД.ММ.ГГГГ.';
            if (props.min && value.value < props.min) return `Укажите дату не раньше ${format(props.min)}.`;
            if (props.max && value.value > props.max) return `Укажите дату не позже ${format(props.max)}.`;
            return '';
        });
        Vue.watchEffect(() => textInput.value?.setCustomValidity(validationMessage.value));
        Vue.watch(() => props.modelValue, modelValue => {
            if (modelValue !== lastEditedValue) draft.value = format(modelValue);
            lastEditedValue = undefined;
        });

        const updateModel = () => {
            const next = value.value;
            if (next === (props.modelValue || '')) return;
            lastEditedValue = next;
            emit('update:modelValue', next);
            if (next) emit('change', next);
        };
        const typeDate = event => {
            draft.value = event.target.value;
            updateModel();
        };
        const chooseDate = event => {
            draft.value = format(event.target.value);
            updateModel();
        };
        const formatOnBlur = () => {
            if (value.value) draft.value = format(value.value);
        };
        const showCalendar = () => {
            try { picker.value.showPicker?.(); } catch { picker.value.focus(); }
        };
        return { draft, textInput, picker, validationMessage, typeDate, chooseDate, formatOnBlur, showCalendar };
    },
    render: window.elunaviRenders.dateField,
    template: `
        <span class="date-field">
            <input ref="textInput" v-bind="$attrs" type="text" inputmode="numeric" autocomplete="off"
                :placeholder="month ? 'ММ.ГГГГ' : 'ДД.ММ.ГГГГ'" :value="draft"
                :required="required" :disabled="disabled" :aria-invalid="draft && validationMessage ? 'true' : null"
                class="date-field__text" @input="typeDate" @blur="formatOnBlur">
            <span class="date-field__icon" aria-hidden="true"></span>
            <input ref="picker" class="date-field__picker" :type="month ? 'month' : 'date'"
                :aria-label="month ? 'Выбрать месяц в календаре' : 'Выбрать дату в календаре'"
                :value="modelValue || ''" :min="min" :max="max" :disabled="disabled"
                @click="showCalendar" @keydown.enter.prevent="showCalendar" @keydown.space.prevent="showCalendar" @change="chooseDate">
        </span>
    `
};
