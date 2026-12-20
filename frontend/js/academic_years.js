const { createApp, ref, computed, onMounted, watch } = Vue;
document.body.classList.add('academic-years-page');
createApp({ render: window.elunaviRenders["academic_years.html"], setup() {
    const years=ref([]), groups=ref([]), terms=ref([]), daysOff=ref([]), selectedGroupId=ref(null), editingId=ref(null), editingTermId=ref(null), errorMessage=ref(''), notice=ref('');
    const yearError = ref(''), termError = ref(''), deletingYearId = ref(null);
    const form=ref({name:'',start_date:'',end_date:''}), termForm=ref({start_date:'',end_date:'',weekly_hours_limit:null}), calendarMonth=ref('');
    const activeYear=computed(()=>years.value.find(year=>year.is_active)||null), activeYearId=computed(()=>activeYear.value?.id||null);
    const groupTerms=computed(()=>terms.value.filter(term=>Number(term.group_id)===Number(selectedGroupId.value)).sort((a,b)=>a.term_number-b.term_number));
    const termWeeks=computed(()=>{if(!termForm.value.start_date||!termForm.value.end_date)return null;const days=(new Date(`${termForm.value.end_date}T00:00:00`)-new Date(`${termForm.value.start_date}T00:00:00`))/86400000+1;return days>0?Math.ceil(days/7):null});
    const localDate=value=>`${value.getFullYear()}-${String(value.getMonth()+1).padStart(2,'0')}-${String(value.getDate()).padStart(2,'0')}`;
    const selectedMonth=computed(()=>new Date(`${calendarMonth.value||activeYear.value?.start_date?.slice(0,7)||new Date().toISOString().slice(0, 7)}-01T00:00:00`));
    const calendarTitle=computed(()=>selectedMonth.value.toLocaleDateString('ru-RU',{month:'long',year:'numeric'}));
    const calendarDays=computed(()=>{const d=selectedMonth.value, first=new Date(d.getFullYear(),d.getMonth(),1), offset=(first.getDay()+6)%7, count=new Date(d.getFullYear(),d.getMonth()+1,0).getDate();return Array.from({length:offset+count},(_,i)=>{if(i<offset)return null;const x=new Date(d.getFullYear(),d.getMonth(),i-offset+1),value=localDate(x);return {value,number:x.getDate(),sunday:x.getDay()===0,outside:!activeYear.value||value<activeYear.value.start_date||value>activeYear.value.end_date,off:daysOff.value.some(item=>item.day_date===value)}})});
    const loadTerms=async()=>{if(!activeYearId.value){terms.value=[];return;}const r=await fetch(`/group-terms/?academic_year_id=${activeYearId.value}`);if(r.ok)terms.value=await r.json()};
    const loadDaysOff=async()=>{if(!activeYearId.value){daysOff.value=[];return;}const r=await fetch(`/academic-days-off/?academic_year_id=${activeYearId.value}`);if(r.ok)daysOff.value=await r.json()};
    const load = async () => {
        try {
            const response = await fetch('/academic-years/');
            if (!response.ok) throw new Error('Не удалось загрузить учебные годы.');
            years.value = await response.json();
            groups.value = await fetchYearResource('groups', activeYearId.value);
            if (!groups.value.some(group => group.id === selectedGroupId.value)) {
                selectedGroupId.value = groups.value[0]?.id ?? null;
            }
            if (!calendarMonth.value && activeYear.value) calendarMonth.value = activeYear.value.start_date.slice(0, 7);
            await Promise.all([loadTerms(), loadDaysOff()]);
        } catch (error) {
            errorMessage.value = error.message;
        }
    };
    const failed=async (r, target=errorMessage)=>{const d=await r.json().catch(()=>({}));target.value=d.detail||'Не удалось сохранить изменения'};
    const save = async () => {
        yearError.value = '';
        const yearId = editingId.value;
        const data = yearId ? form.value : { ...form.value, is_active: years.value.length === 0 };
        const response = await fetch(yearId ? `/academic-years/${yearId}` : '/academic-years/', {
            method: yearId ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data),
        });
        if (!response.ok) return failed(response, yearError);
        reset();
        await load();
    };
    const activate = async year => {
        if (!confirm(`Сделать «${year.name}» активным учебным годом для всех?`)) return;
        errorMessage.value = '';
        const response = await fetch(`/academic-years/${year.id}/activate`, { method: 'POST' });
        if (!response.ok) return failed(response);
        calendarMonth.value = year.start_date.slice(0, 7);
        await load();
    };
    const removeYear = async year => {
        if (!year.can_delete || deletingYearId.value !== null) return;
        if (!confirm(`Удалить пустой учебный год «${year.name}»?`)) return;
        deletingYearId.value = year.id;
        errorMessage.value = '';
        try {
            const response = await fetch(`/academic-years/${year.id}`, { method: 'DELETE' });
            if (!response.ok) {
                await failed(response);
                if (response.status === 404 || response.status === 409) await load();
                return;
            }
            years.value = years.value.filter(item => item.id !== year.id);
            if (editingId.value === year.id) reset();
        } catch {
            if (!errorMessage.value) errorMessage.value = 'Не удалось удалить учебный год. Обновите страницу.';
        } finally {
            deletingYearId.value = null;
        }
    };
    const addTerm=async()=>{const n=Math.max(0,...groupTerms.value.map(term=>term.term_number))+1;if(!selectedGroupId.value||!termForm.value.start_date||!termForm.value.end_date||!activeYearId.value)return;const r=await fetch('/group-terms/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:selectedGroupId.value,academic_year_id:activeYearId.value,term_number:n,name:`${n} семестр`,...termForm.value,weekly_hours_limit:termForm.value.weekly_hours_limit || null})});if(!r.ok)return failed(r);termForm.value={start_date:'',end_date:'',weekly_hours_limit:null};await loadTerms()};
    const lockTerm=async t=>{if(!confirm(`Завершить ${t.name}?`))return;const r=await fetch(`/group-terms/${t.id}/lock`,{method:'POST'});if(r.ok)await loadTerms()};
    const editTerm=t=>{termError.value='';termForm.value={start_date:t.start_date,end_date:t.end_date,weekly_hours_limit:t.weekly_hours_limit};editingTermId.value=t.id};
    const saveTerm = async () => {
        const term = groupTerms.value.find(item => item.id === editingTermId.value);
        if (!term) return;
        termError.value = '';
        const response = await fetch(`/group-terms/${term.id}`, {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                group_id: term.group_id, academic_year_id: term.academic_year_id,
                term_number: term.term_number, name: term.name, ...termForm.value,
                weekly_hours_limit: termForm.value.weekly_hours_limit || null,
            }),
        });
        if (!response.ok) return failed(response, termError);
        editingTermId.value = null;
        termForm.value = { start_date: '', end_date: '', weekly_hours_limit: null };
        await loadTerms();
    };
    const deleteTerm=async t=>{if(!confirm(`Удалить ${t.name}?`))return;const r=await fetch(`/group-terms/${t.id}`,{method:'DELETE'});if(r.ok)await loadTerms();else failed(r)};
    const toggleDayOff=async day=>{if(!day||day.sunday||day.outside)return;notice.value='';const item=daysOff.value.find(x=>x.day_date===day.value);if(!item&&!confirm(`Точно сделать выходной на ${formatDate(day.value)}?`))return;const r=item?await fetch(`/academic-days-off/${item.id}`,{method:'DELETE'}):await fetch('/academic-days-off/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({academic_year_id:activeYearId.value,day_date:day.value,title:'Общий выходной'})});if(!r.ok)return failed(r);const removed=Number(r.headers.get('X-Removed-Schedule-Entries')||0);notice.value=item?'Дата снова доступна для расписания.':`Дата стала общим выходным. Удалено занятий: ${removed}.`;await loadDaysOff()};
    const previousMonth=()=>{const d=new Date(selectedMonth.value.getFullYear(),selectedMonth.value.getMonth()-1,1);calendarMonth.value=localDate(d).slice(0,7)};
    const nextMonth=()=>{const d=new Date(selectedMonth.value.getFullYear(),selectedMonth.value.getMonth()+1,1);calendarMonth.value=localDate(d).slice(0,7)};
    const edit=y=>{yearError.value='';editingId.value=y.id;form.value={name:y.name,start_date:y.start_date,end_date:y.end_date}}, reset=()=>{editingId.value=null;form.value={name:'',start_date:'',end_date:''}};
    watch(selectedGroupId,()=>{termError.value='';termForm.value={start_date:'',end_date:'',weekly_hours_limit:null};editingTermId.value=null});onMounted(load);
    return {formatDate,years,activeYear,groups,selectedGroupId,groupTerms,termForm,termWeeks,form,editingId,editingTermId,errorMessage,yearError,termError,notice,calendarMonth,calendarTitle,calendarDays,save,activate,edit,reset,removeYear,deletingYearId,addTerm,lockTerm,editTerm,saveTerm,deleteTerm,toggleDayOff,previousMonth,nextMonth};
} }).component('date-field', DateField).mount('#app');
