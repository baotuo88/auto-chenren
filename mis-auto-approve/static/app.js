const form = document.querySelector('#approve-form');
const dialog = document.querySelector('#confirm-dialog');
const codeInput = document.querySelector('#material-code');
const activeTask = document.querySelector('#active-task');

form?.addEventListener('submit', (event) => {
  event.preventDefault();
  const code = codeInput.value.trim().toUpperCase();
  if (!codeInput.checkValidity()) {
    codeInput.reportValidity();
    return;
  }
  document.querySelector('#confirm-code').textContent = code;
  dialog.showModal();
});

dialog?.addEventListener('close', async () => {
  if (dialog.returnValue !== 'confirm') return;
  const code = codeInput.value.trim().toUpperCase();
  const body = new URLSearchParams({
    csrf_token: window.APP_CSRF,
    material_code: code,
    confirmed_code: code,
  });
  setActiveTask(code, 'queued', '正在创建任务');
  try {
    const response = await fetch('/tasks', { method: 'POST', body });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '任务创建失败');
    pollTask(data.task_id, code);
  } catch (error) {
    setActiveTask(code, 'failed', error.message);
  }
});

async function pollTask(taskId, code) {
  try {
    const response = await fetch(`/api/tasks/${taskId}`);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '读取任务失败');
    setActiveTask(code, data.task.status, data.task.message);
    if (['queued', 'running'].includes(data.task.status)) {
      window.setTimeout(() => pollTask(taskId, code), 2000);
    } else {
      await refreshTasks();
    }
  } catch (error) {
    setActiveTask(code, 'failed', error.message);
  }
}

function setActiveTask(code, status, message) {
  if (!activeTask) return;
  activeTask.hidden = false;
  document.querySelector('#task-code').textContent = code;
  document.querySelector('#task-message').textContent = message;
  const state = document.querySelector('#task-state');
  state.className = `task-state ${status}`;
  state.textContent = statusLabel(status);
}

document.querySelector('#refresh-tasks')?.addEventListener('click', () => refreshTasks());

// 当前页码: 初始值取服务端渲染的分页信息, 之后由翻页按钮维护。
let currentPage = Number(document.querySelector('#pager')?.dataset.currentPage) || 1;

function currentPageSize() {
  const val = Number(document.querySelector('#filter-form [name="page_size"]')?.value);
  return [20, 50, 100].includes(val) ? val : 20;
}

function currentFilterQuery() {
  const form = document.querySelector('#filter-form');
  if (!form) return '';
  const params = new URLSearchParams();
  const status = form.querySelector('[name="status"]')?.value;
  const source = form.querySelector('[name="source"]')?.value;
  const q = form.querySelector('[name="q"]')?.value?.trim();
  const dateFrom = form.querySelector('[name="date_from"]')?.value?.trim();
  const dateTo = form.querySelector('[name="date_to"]')?.value?.trim();
  if (status && status !== 'all') params.set('status', status);
  if (source && source !== 'all') params.set('source', source);
  if (q) params.set('q', q);
  if (dateFrom) params.set('date_from', dateFrom);
  if (dateTo) params.set('date_to', dateTo);
  params.set('page', currentPage);
  params.set('page_size', currentPageSize());
  const query = params.toString();
  return query ? `?${query}` : '';
}

// 翻页按钮 + 每页条数切换: 走 AJAX 刷新, 不整页跳转。
document.querySelector('#pager')?.addEventListener('click', (event) => {
  const btn = event.target.closest('button[data-page]');
  if (!btn || btn.disabled) return;
  const target = Number(btn.dataset.page);
  if (target >= 1) {
    currentPage = target;
    refreshTasks();
  }
});

// 每页条数变化时回到第 1 页; 筛选条件变化(表单提交)本就整页刷新, 无需额外处理。
document.querySelector('#filter-form [name="page_size"]')?.addEventListener('change', () => {
  currentPage = 1;
  refreshTasks();
});

function renderPager(pg) {
  if (!pg) return;
  const info = document.querySelector('#pager-info');
  if (info) {
    info.textContent = pg.total
      ? `第 ${pg.start}–${pg.end} 条 / 共 ${pg.total} 条 · 第 ${pg.page}/${pg.total_pages} 页`
      : '共 0 条';
  }
  const prev = document.querySelector('#pager-prev');
  const next = document.querySelector('#pager-next');
  if (prev) {
    prev.disabled = !pg.has_prev;
    prev.dataset.page = pg.page - 1;
  }
  if (next) {
    next.disabled = !pg.has_next;
    next.dataset.page = pg.page + 1;
  }
  // 服务端可能因越界把 page 收敛回有效范围, 同步回本地。
  currentPage = pg.page;
}

function applyStats(stats) {
  if (!stats) return;
  document.querySelectorAll('[data-stat]').forEach((el) => {
    const key = el.getAttribute('data-stat');
    if (key in stats) el.textContent = stats[key];
  });
}

async function refreshTasks() {
  const tbody = document.querySelector('#task-table');
  if (!tbody) return;
  // 刷新期间禁用按钮并给出"刷新中"反馈, 避免连点; 网络抖动/后端偶发错误时
  // 走 catch 明确提示, 而不是静默什么都不发生(那样用户会以为"刷新坏了")。
  const btn = document.querySelector('#refresh-tasks');
  const btnText = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = '刷新中…';
  }
  try {
    const response = await fetch(`/api/tasks${currentFilterQuery()}`);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '读取任务失败');
    applyStats(data.stats);
    renderPager(data.pagination);
    if (!data.tasks.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty">没有符合条件的记录</td></tr>';
      return;
    }
    tbody.replaceChildren(...data.tasks.map((task) => {
    const row = document.createElement('tr');
    [task.material_code, task.source === 'web' ? 'Web 手工' : '企业邮箱'].forEach((text, index) => {
      const cell = document.createElement('td');
      cell.textContent = text;
      if (index === 0) cell.className = 'mono';
      row.appendChild(cell);
    });
    const status = document.createElement('td');
    const badge = document.createElement('span');
    badge.className = `task-state ${task.status}`;
    badge.textContent = statusLabel(task.status);
    status.appendChild(badge);
    row.appendChild(status);
    const message = document.createElement('td');
    message.textContent = task.message;
    row.appendChild(message);
    const time = document.createElement('td');
    time.className = 'mono subdued';
    time.textContent = task.updated_at;
    row.appendChild(time);
    return row;
    }));
  } catch (error) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty">刷新失败: ${error.message}，请重试</td></tr>`;
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = btnText;
    }
  }
}

document.querySelectorAll('[data-poll-sec]').forEach((button) => {
  button.addEventListener('click', () => {
    const input = document.querySelector('#poll_interval_sec');
    if (!input) return;
    input.value = button.getAttribute('data-poll-sec') || '';
    document.querySelectorAll('[data-poll-sec]').forEach((item) => {
      item.classList.toggle('active', item === button);
    });
  });
});

// 起始时间快捷按钮: 填入本地时区的 datetime-local 值 (YYYY-MM-DDTHH:mm)
function localDatetimeValue(date) {
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

document.querySelectorAll('[data-since-preset]').forEach((button) => {
  button.addEventListener('click', () => {
    const input = document.querySelector('#mail_since');
    if (!input) return;
    const preset = button.getAttribute('data-since-preset');
    if (preset === 'clear') {
      input.value = '';
    } else if (preset === 'today') {
      const d = new Date();
      d.setHours(0, 0, 0, 0);
      input.value = localDatetimeValue(d);
    } else {
      input.value = localDatetimeValue(new Date());
    }
  });
});

function statusLabel(status) {
  return { queued: '排队中', running: '执行中', success: '成功', failed: '失败', skipped: '跳过' }[status] || status;
}
