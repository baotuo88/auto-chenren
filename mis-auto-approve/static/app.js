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

document.querySelector('#refresh-tasks')?.addEventListener('click', refreshTasks);

async function refreshTasks() {
  const tbody = document.querySelector('#task-table');
  if (!tbody) return;
  const response = await fetch('/api/tasks');
  const data = await response.json();
  if (!response.ok) return;
  if (!data.tasks.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="empty">暂无执行记录</td></tr>';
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

function statusLabel(status) {
  return { queued: '排队中', running: '执行中', success: '成功', failed: '失败' }[status] || status;
}
