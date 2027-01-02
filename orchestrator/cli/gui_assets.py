"""Client-side JavaScript asset for the Chairman GUI."""

from __future__ import annotations

_GUI_SCRIPT = r"""
let csrf = document.body.dataset.csrf;
let deliverySnapshotId = document.getElementById('git').dataset.snapshotId || '';
let actionPending = false;
let refreshing = null;
let actionVersion = 0;
let statusCurrent = true;
let observedDeliveryError = document.getElementById('git').dataset.validationError || '';
let deliveryInvalid = !!observedDeliveryError;
let previewPending = false;
let requestedPreview = null;
let latestControls = new Map();
let latestStyles = new Map();
const pendingReadings = new Map();
const readingMarkup = new Map();
for (const id of ['tasks', 'reports', 'current-review']) {
  const node = document.getElementById(id);
  readingMarkup.set(node, node.innerHTML);
}
let pendingGit = null;
let pendingWorkflow = null;
let decisionTitle = document.getElementById('decision-copy').querySelector('h3').textContent;
let decisionExplanation = document.getElementById('decision-copy').querySelector('p').textContent;
const readingNotice = '資料已更新，目前保留閱讀內容';
function controls(root=document) {
  return Array.from(root.querySelectorAll('button[data-action]'));
}
function rememberControls(root) {
  latestControls = new Map(controls(root).map(node =>
    [node.dataset.action, node.dataset.enabled === 'true']));
  latestStyles = new Map(controls(root).map(node => [node.dataset.action, node.className]));
}
rememberControls(document);
function message(id, text) {
  const node = document.getElementById(id);
  if (node && node.textContent !== text) node.textContent = text;
}
function selectedWithin(node) {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed) return false;
  if (node.contains(selection.anchorNode) || node.contains(selection.focusNode)) return true;
  return Array.from({length:selection.rangeCount || 0}, (_, i) => selection.getRangeAt(i))
    .some(range => range.intersectsNode(node));
}
function preserveDeliverySelection(event) {
  const preview = document.getElementById('git').querySelector('[data-preview]');
  if (event.button === 0 && selectedWithin(preview)) event.preventDefault();
}
function protectedNode(node) {
  return selectedWithin(node) || node.contains(document.activeElement);
}
function readingProtected(node) {
  return protectedNode(node) || node.open === true ||
    Array.from(node.querySelectorAll('details[data-detail]')).some(detail => detail.open);
}
function patchReading(current, incoming, feedbackId, key='') {
  const markup = incoming.innerHTML;
  if (markup !== readingMarkup.get(current)) {
    pendingReadings.set(current, {incoming, feedbackId, key});
    if (readingProtected(current)) {
      message(feedbackId, readingNotice);
      return false;
    }
    if (key) patchList(current, incoming, key);
    else patchRegion(current, incoming);
    readingMarkup.set(current, markup);
  }
  pendingReadings.delete(current);
  message(feedbackId, '');
  return true;
}
function patchRegion(current, incoming, preserve=true) {
  if (current.innerHTML !== incoming.innerHTML) {
    if (preserve && protectedNode(current)) return false;
    const top = current.scrollTop, left = current.scrollLeft;
    const open = new Map(Array.from(current.querySelectorAll('details[data-detail]'))
      .map(node => [node.dataset.detail, node.open]));
    const scrolls = Array.from(current.querySelectorAll('pre')).map(node => [node.scrollTop, node.scrollLeft]);
    current.innerHTML = incoming.innerHTML;
    current.querySelectorAll('pre').forEach((node, index) => {
      if (scrolls[index]) [node.scrollTop, node.scrollLeft] = scrolls[index];
    });
    current.querySelectorAll('details[data-detail]').forEach(node => {
      if (open.has(node.dataset.detail)) node.open = open.get(node.dataset.detail);
    });
    current.scrollTop = top;
    current.scrollLeft = left;
  }
  return true;
}
function patchList(current, incoming, key) {
  const existing = new Map(Array.from(current.children).map(node => [node.dataset[key], node]));
  const wanted = new Set();
  let previous = null;
  for (const next of Array.from(incoming.children)) {
    const id = next.dataset[key];
    wanted.add(id);
    let node = existing.get(id);
    if (node) {
      if (key === 'report') {
        patchRegion(node.querySelector('pre'), next.querySelector('pre'));
        patchRegion(node.querySelector('summary'), next.querySelector('summary'));
      } else {
        patchRegion(node, next);
        if (key === 'action') {
          node.className = next.className;
          node.dataset.enabled = next.dataset.enabled;
          if (next.dataset.snapshotId) node.dataset.snapshotId = next.dataset.snapshotId;
        }
      }
    } else {
      node = next;
      current.appendChild(node);
    }
    // Moving a selected or focused subtree can destroy a native Range.
    const desired = previous ? previous.nextElementSibling : current.firstElementChild;
    if (node !== desired && !protectedNode(current)) current.insertBefore(node, desired);
    previous = node;
  }
  for (const node of Array.from(current.children)) {
    if (!wanted.has(node.dataset[key]) && !protectedNode(node) &&
        !(key === 'report' && node.open)) node.remove();
  }
}
function applyWorkflowUpdate() {
  if (!pendingWorkflow) return;
  const current = document.getElementById('workflow-status');
  // The container survives replacement; selected or focused descendants must remain.
  const preserve = current !== document.activeElement || selectedWithin(current);
  const applied = patchRegion(current, pendingWorkflow, preserve);
  message('workflow-reading-status', applied ? '' :
    readingNotice + '。最新任務概況：' + pendingWorkflow.textContent.trim().replace(/\s+/g, ' '));
  if (applied) pendingWorkflow = null;
}
function applyGitUpdate(reveal=false) {
  if (!pendingGit) return;
  const {nextGit, completed, waitingForDelivery} = pendingGit;
  const git = document.getElementById('git');
  const currentPreview = git.querySelector('[data-preview]');
  const nextPreview = nextGit.querySelector('[data-preview]');
  const confirming = !!git.querySelector('[data-action="confirm-delivery"]');
  if (!reveal && (requestedPreview || (confirming && waitingForDelivery && !completed))) return;
  const currentText = currentPreview.querySelector('pre'), nextText = nextPreview.querySelector('pre');
  const sameContent = git.dataset.snapshotId === nextGit.dataset.snapshotId &&
    (currentText ? currentText.innerHTML : '') === (nextText ? nextText.innerHTML : '');
  if (!reveal && (!sameContent || (completed && confirming)) && readingProtected(currentPreview)) {
    message('git-reading-status', readingNotice);
    return;
  }
  if (sameContent)
    patchList(document.getElementById('delivery-actions'), nextGit.querySelector('#delivery-actions'), 'action');
  else if (reveal)
    currentPreview.innerHTML = nextPreview.innerHTML;
  else
    patchRegion(currentPreview, nextPreview);
  deliverySnapshotId = completed ? '' : nextGit.dataset.snapshotId;
  git.dataset.snapshotId = deliverySnapshotId;
  git.dataset.presented = nextGit.dataset.presented;
  git.dataset.validationError = nextGit.dataset.validationError;
  git.dataset.delivered = nextGit.dataset.delivered;
  if (waitingForDelivery && nextGit.dataset.presented === 'true' && deliverySnapshotId &&
      (reveal || !confirming || !sameContent)) {
    // Newly applied confirmation controls must be visible with their snapshot.
    currentPreview.querySelectorAll('details[data-detail="git-impact"]').forEach(node => {
      node.open = true;
    });
  }
  if (!waitingForDelivery) {
    deliveryInvalid = false;
    if (!completed) message('delivery-feedback', '');
  }
  pendingGit = null;
  message('git-reading-status', '');
}
function revealDeliveryPreview() {
  if (actionPending || !statusCurrent || !requestedPreview || !pendingGit) return;
  applyGitUpdate(true);
  requestedPreview = null;
  deliveryInvalid = false;
  message('action-feedback', `已展示本次快照 ${deliverySnapshotId}。`);
  message('delivery-feedback', '請檢視 Git 影響與驗收結果，再另行確認交付。');
  const heading = document.getElementById('git').querySelector('details[data-detail="git-impact"] summary');
  heading.focus({preventScroll:true});
  heading.scrollIntoView({block:'start'});
  updateAvailability();
}
function flushReadingUpdates() {
  if (actionPending) return;
  const x = window.scrollX, y = window.scrollY;
  for (const [current, {incoming, feedbackId, key}] of Array.from(pendingReadings))
    patchReading(current, incoming, feedbackId, key);
  applyWorkflowUpdate();
  applyGitUpdate();
  updateAvailability();
  window.scrollTo(x, y);
}
function updateDecisionCopy() {
  let title = decisionTitle, explanation = decisionExplanation;
  const waitingForPreview = pendingGit && pendingGit.waitingForDelivery && pendingGit.changed &&
    pendingGit.nextGit.dataset.presented === 'true';
  const hasConfirmation = !!document.getElementById('git').querySelector('[data-action="confirm-delivery"]');
  if (previewPending) {
    title = '正在展示 Git 影響';
    explanation = '請等候本次快照。';
  } else if (latestControls.get('deliver{}') === true &&
      ((deliveryInvalid && hasConfirmation) || requestedPreview || waitingForPreview)) {
    if (requestedPreview) {
      title = '新 Git 展示尚待套用';
      explanation = '目前保留閱讀內容；請使用「查看本次快照」開啟新展示，再另行確認交付。';
    } else if (!deliveryInvalid && waitingForPreview) {
      title = '新 Git 展示尚待套用';
      explanation = '目前保留閱讀內容；請收合 Git 區塊並結束選取或焦點閱讀，套用新展示後才能另行確認交付。';
    } else {
      title = 'Git 影響已變更，請重新展示';
      explanation = '舊確認已停用。請使用「展示 Git 影響」重新展示並檢視，再另行確認交付。';
    }
  }
  const current = document.getElementById('decision-copy');
  const heading = current.querySelector('h3'), content = current.querySelector('p');
  if ((heading.textContent !== title || content.textContent !== explanation) && protectedNode(current)) {
    message('decision-status', title + '。' + explanation);
    return;
  }
  if (heading.textContent !== title) heading.textContent = title;
  if (content.textContent !== explanation) content.textContent = explanation;
  message('decision-status', '');
}
function updateAvailability() {
  updateDecisionCopy();
  const view = document.getElementById('delivery-preview-view');
  view.hidden = !requestedPreview;
  view.disabled = view.hidden || actionPending || !statusCurrent;
  controls().forEach(node => {
    if (node === view) return;
    const confirm = node.dataset.action === 'confirm-delivery';
    const bound = !!node.dataset.snapshotId;
    node.className = latestStyles.get(node.dataset.action) || 'secondary';
    if (confirm && deliveryInvalid) node.className = 'secondary';
    if (node.dataset.action === 'deliver{}' && deliveryInvalid &&
        latestControls.get(node.dataset.action) === true) node.className = 'primary';
    node.disabled = actionPending || !statusCurrent ||
      latestControls.get(node.dataset.action) !== true ||
      (bound && (deliveryInvalid || node.dataset.snapshotId !== deliverySnapshotId));
  });
}
function invalidateDelivery() {
  deliveryInvalid = true;
  if (!requestedPreview)
    message('delivery-feedback', 'Git 展示已變更或驗證未通過，請重新展示並檢視 Git 影響；舊確認已停用。');
  updateAvailability();
}
function rejectDeliveryPreview(reason) {
  const {id} = requestedPreview;
  requestedPreview = null;
  invalidateDelivery();
  message('action-feedback', `本次快照 ${id} 無法展示：${reason}。請重新展示 Git 影響。`);
}
async function refresh(afterAction=false) {
  if (actionPending && !afterAction) return false;
  if (refreshing) {
    if (!afterAction) return false;
    await refreshing;
  }
  refreshing = refreshPage(afterAction);
  try { return await refreshing; } finally { refreshing = null; }
}
async function refreshPage(afterAction) {
  const version = actionVersion;
  try {
    // Keep workflow decisions in the server-rendered controls.
    const response = await fetch('/', {credentials:'same-origin', cache:'no-store'});
    if (!response.ok) throw new Error('Status request failed');
    const incoming = new DOMParser().parseFromString(await response.text(), 'text/html');
    const ids = ['workflow-status', 'tasks', 'task-form', 'actions', 'git', 'reports', 'reset-actions', 'delivery-actions', 'display-actions', 'decision-copy', 'current-review', 'evidence-summary', 'plan-acceptance'];
    if (!ids.every(id => incoming.getElementById(id)) || !incoming.body.dataset.csrf ||
        !incoming.getElementById('state') ||
        !incoming.getElementById('task-form').querySelector('textarea'))
      throw new Error('Incomplete status page');
    for (const [id, key] of [['reports', 'report'], ['tasks', 'task']]) {
      const nodes = Array.from(incoming.getElementById(id).children);
      if (nodes.some(node => !node.dataset[key]) ||
          new Set(nodes.map(node => node.dataset[key])).size !== nodes.length ||
          (key === 'report' && nodes.some(node => !node.querySelector('pre') || !node.querySelector('summary'))))
        throw new Error('Invalid status items');
    }
    if (!incoming.getElementById('git').querySelector('[data-preview]'))
      throw new Error('Missing delivery content');
    const nextControls = controls(incoming);
    if (nextControls.some(node => !['true', 'false'].includes(node.dataset.enabled)) ||
        new Set(nextControls.map(node => node.dataset.action)).size !== nextControls.length)
      throw new Error('Invalid controls');
    if ((actionPending && !afterAction) || version !== actionVersion) return false;
    const x = window.scrollX, y = window.scrollY;
    rememberControls(incoming);
    const git = document.getElementById('git'), nextGit = incoming.getElementById('git');
    const currentPreview = git.querySelector('[data-preview]');
    const nextPreview = nextGit.querySelector('[data-preview]');
    const confirmingDelivery = !!git.querySelector('[data-action="confirm-delivery"]');
    const nextState = incoming.getElementById('state').textContent;
    const waitingForDelivery = nextState === 'WAITING_FOR_DELIVERY';
    const deliveryCompleted = nextState === 'COMPLETED' &&
      nextGit.dataset.delivered === 'true';
    const validationError = nextGit.dataset.validationError || '';
    if (validationError && validationError !== observedDeliveryError) invalidateDelivery();
    observedDeliveryError = validationError;
    if (requestedPreview) {
      // The worker may still report the error that prompted this successful preview.
      const newError = validationError !== requestedPreview.error && validationError;
      if (newError || !waitingForDelivery || nextGit.dataset.presented !== 'true' ||
          nextGit.dataset.snapshotId !== requestedPreview.id ||
          !nextPreview.querySelector('details[data-detail="git-impact"] summary'))
        rejectDeliveryPreview(newError || '最新交付狀態與回應不符');
    }
    const currentText = currentPreview.querySelector('pre'), nextText = nextPreview.querySelector('pre');
    const changed = git.dataset.snapshotId !== nextGit.dataset.snapshotId ||
      (currentText ? currentText.innerHTML : '') !== (nextText ? nextText.innerHTML : '') ||
      (git.dataset.presented === 'true' && nextGit.dataset.presented !== 'true');
    if (confirmingDelivery && changed && !requestedPreview && !deliveryCompleted) invalidateDelivery();
    pendingWorkflow = incoming.getElementById('workflow-status');
    applyWorkflowUpdate();
    patchRegion(document.getElementById('evidence-summary'), incoming.getElementById('evidence-summary'));
    patchRegion(document.getElementById('plan-acceptance'), incoming.getElementById('plan-acceptance'));
    const nextDecision = incoming.getElementById('decision-copy');
    decisionTitle = nextDecision.querySelector('h3').textContent;
    decisionExplanation = nextDecision.querySelector('p').textContent;
    patchReading(document.getElementById('current-review'), incoming.getElementById('current-review'), 'review-reading-status');
    patchReading(document.getElementById('tasks'), incoming.getElementById('tasks'), 'tasks-reading-status', 'task');
    const form = document.getElementById('task-form');
    if (!form.contains(document.activeElement) && !form.querySelector('textarea').value)
      form.hidden = incoming.getElementById('task-form').hidden;
    patchList(document.getElementById('actions'), incoming.getElementById('actions'), 'action');
    patchList(document.getElementById('reset-actions'), incoming.getElementById('reset-actions'), 'action');
    patchList(document.getElementById('display-actions'), incoming.getElementById('display-actions'), 'action');
    if (deliveryCompleted) {
      deliveryInvalid = false;
      deliverySnapshotId = '';
      // Disable confirmation now; applyGitUpdate removes it after reading ends.
      updateAvailability();
      message('delivery-feedback', '交付已完成，詳細結果請查看最終報告。');
    }
    // Keep confirmation controls inside the snapshot they actually describe.
    pendingGit = {nextGit, completed:deliveryCompleted, waitingForDelivery, changed};
    message('git-reading-status', changed ? readingNotice : '');
    applyGitUpdate();
    patchReading(document.getElementById('reports'), incoming.getElementById('reports'), 'reports-reading-status', 'report');
    csrf = incoming.body.dataset.csrf;
    statusCurrent = true;
    updateAvailability();
    if (deliveryInvalid) invalidateDelivery();
    window.scrollTo(x, y);
    message('last-refresh', '最後成功更新：' + new Date().toLocaleString());
    message('connection-status', '連線正常');
    message('refresh-error', '');
    return true;
  } catch(error) {
    statusCurrent = false;
    updateAvailability();
    message('connection-status', '連線異常，操作暫停');
    message('refresh-error', '更新失敗，正在顯示上次資料');
    return false;
  }
}
async function promptAcceptance(kind, criterionId='', status='') {
  const promptText = {
    plan: '請輸入要調整的驗收項目與修訂內容。',
    confirm: '驗收仍有待驗證項目。請輸入接受這些待驗證項目並交付的理由。',
    verify: `請輸入 ${criterionId} 的實際觀察結果及驗證環境。`,
    revise: '請輸入需要修訂的原因及預期結果。'
  };
  const criterionIds = kind === 'revise' ? Array.from(
    document.querySelectorAll('input[name="acceptance-criterion"]:checked'), input => input.value
  ) : [criterionId];
  if (kind === 'revise' && !criterionIds.length) {
    message('delivery-feedback', '請選取至少一個要修訂的驗收項目。');
    return;
  }
  const reason = window.prompt(promptText[kind]);
  if (reason === null) return;
  if (!reason.trim() || reason.length > 2000) {
    message('action-feedback', '請輸入 1 至 2000 字。');
    return;
  }
  if (kind === 'plan') {
    await post('/api/review', {decision:'revise', reason});
  } else if (kind === 'confirm') {
    await post('/api/deliver', {confirm:true, snapshot_id:deliverySnapshotId, reason});
  } else {
    await post('/api/acceptance', {action:kind, snapshot_id:deliverySnapshotId,
      criterion_ids:criterionIds, status, reason});
  }
}
async function post(url, body={}) {
  if (actionPending || !statusCurrent) return;
  const key = url === '/api/task' ? 'task{}' :
    url === '/api/deliver' && body.confirm ? 'confirm-delivery' :
    url === '/api/acceptance' ? (body.action === 'verify' ?
      `acceptance-${body.criterion_ids[0]}-${body.status}` : 'acceptance-revise') :
    url === '/api/review' && body.reason ? 'review-plan-feedback' :
    url.slice('/api/'.length) + JSON.stringify(body, Object.keys(body).sort());
  const control = controls().find(node => node.dataset.action === key);
  if (!control || control.disabled || latestControls.get(key) !== true) return;
  if ((body.confirm || url === '/api/acceptance') && (deliveryInvalid || !deliverySnapshotId ||
      body.snapshot_id !== deliverySnapshotId || control.dataset.snapshotId !== deliverySnapshotId)) {
    invalidateDelivery();
    return;
  }
  actionPending = true;
  actionVersion += 1;
  const previewing = url === '/api/deliver' && !body.confirm;
  if (previewing) {
    previewPending = true;
    requestedPreview = null;
    deliveryInvalid = true;
    message('delivery-feedback', '');
  }
  updateAvailability();
  message('action-feedback', url === '/api/deliver' ?
    (body.confirm ? '正在驗證並處理交付，請等待結果。' : '正在準備交付資料並展示 Git 影響，請等待結果。') :
    '操作處理中，請稍候。');
  try {
    const response = await fetch(url, {
      method:'POST', credentials:'same-origin',
      headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
      body:JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) {
      if (url === '/api/deliver' || url === '/api/acceptance') invalidateDelivery();
      message('action-feedback', '操作未完成：' + (data.error || '伺服器拒絕操作，請檢查最新狀態。') +
        (previewing ? ' 請重新展示 Git 影響。' : ''));
      alert(data.error || '操作失敗');
    } else if (previewing) {
      const id = data.delivery_snapshot_id;
      if (data.delivery_preview_presented === true && typeof id === 'string' && id) {
        requestedPreview = {id, error:data.worker_status?.phase === 'failed' ? data.worker_status.error : ''};
        message('action-feedback', `已取得本次快照 ${id}，正在更新交付預覽。`);
      } else if (data.state === 'COMPLETED') {
        message('action-feedback', '流程已完成，沒有需要確認的 Git 影響；詳細結果請查看最終報告。');
      } else {
        invalidateDelivery();
        message('action-feedback', '展示未完成：伺服器未回傳有效快照。請重新展示 Git 影響。');
      }
    } else {
      if (url === '/api/task') {
        const input = document.querySelector('#task-form textarea');
        if (input.value === body.prompt) input.value = '';
      }
      if (url === '/api/acceptance' && body.action === 'verify') {
        invalidateDelivery();
        message('action-feedback', '已記錄人工驗證。請重新展示並檢視交付快照。');
      } else {
        message('action-feedback', '操作已受理，請依最新狀態查看結果。');
      }
    }
  } catch(error) {
    if (url === '/api/deliver' || url === '/api/acceptance') invalidateDelivery();
    message('action-feedback', '連線或回應異常，操作結果尚未確認；' +
      (previewing ? '請在狀態更新後重新展示 Git 影響。' : '請先等待狀態更新。'));
  } finally {
    const current = await refresh(true);
    actionPending = false;
    previewPending = false;
    if (previewing && requestedPreview) {
      if (!current) {
        rejectDeliveryPreview('無法確認最新交付狀態');
      } else if (selectedWithin(document.getElementById('git').querySelector('[data-preview]'))) {
        message('action-feedback', `本次快照 ${requestedPreview.id} 已準備好。請選擇「查看本次快照」以開啟。`);
        message('delivery-feedback', '新展示尚未套用，目前保留閱讀內容。');
      } else {
        revealDeliveryPreview();
      }
    }
    updateAvailability();
  }
}
document.getElementById('task-form').onsubmit = async (event) => {
  event.preventDefault();
  const prompt = new FormData(event.target).get('prompt');
  // Prompt text is not part of the stable submit-control identity.
  if (actionPending || !statusCurrent || latestControls.get('task{}') !== true) return;
  await post('/api/task', {prompt});
};
async function refreshWhenIdle() {
  await refresh();
  setTimeout(refreshWhenIdle, 3000);
}
setTimeout(refreshWhenIdle, 3000);
if (document.addEventListener) {
  document.addEventListener('toggle', flushReadingUpdates, true);
  document.addEventListener('focusout', () => setTimeout(flushReadingUpdates, 0));
  document.addEventListener('selectionchange', flushReadingUpdates);
}
if (deliveryInvalid) invalidateDelivery();
updateAvailability();
"""
