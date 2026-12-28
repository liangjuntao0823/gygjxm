/* IP 封禁：后台名单、自动规则、白名单和防火墙同步状态。 */
const ipBanState = { data: null, configDirty: false, configRendered: false, loading: false };

const IP_BAN_SOURCE_LABELS = {
  admin: '后台',
  wecom: '企业微信',
  wechat_robot: '微信机器人',
  auto: '自动规则',
  security_watch: '安全巡检'
};

function ipBanTag(text, tone = 'gray') {
  return `<span class="tag ${tone}">${esc(text || '—')}</span>`;
}

function ipBanStatusTag(record) {
  if (record.status === 'active') return ipBanTag('生效中', 'g');
  if (record.status === 'revoked') return ipBanTag('已解封', 'gray');
  if (record.status === 'expired') return ipBanTag('已到期', 'gray');
  return ipBanTag(record.status || '未知', 'a');
}

function ipBanFirewallHtml(record) {
  const status = String(record.firewallStatus || 'pending');
  const message = record.firewallMessage || '';
  if (status === 'applied') {
    return `<span class="ipban-firewall is-ok">● ${esc(message || '防火墙已生效')}</span>`;
  }
  if (status === 'removed') {
    return `<span class="ipban-firewall">○ ${esc(message || '规则已移除')}</span>`;
  }
  if (status === 'failed') {
    return `<span class="ipban-firewall is-failed">! ${esc(message || '同步失败')}</span>`;
  }
  if (status === 'pending_remove') {
    return `<span class="ipban-firewall is-pending">… ${esc(message || '等待移除')}</span>`;
  }
  return `<span class="ipban-firewall is-pending">… ${esc(message || '等待防火墙助手同步')}</span>`;
}

function ipBanFillDurationSelect(select, choices, selected) {
  if (!select) return;
  if (select.dataset.filled !== '1') {
    select.innerHTML = (choices || []).map(item =>
      `<option value="${esc(item.value)}">${esc(item.label)}</option>`
    ).join('');
    select.dataset.filled = '1';
  }
  if (selected !== undefined && selected !== null && selected !== '') {
    select.value = String(selected);
  }
}

function renderIpBanSummary(data) {
  const c = data.counts || {};
  const fw = data.firewall || {};
  $('ipban-summary').innerHTML = `
    <div class="mini-stat"><b>${c.active || 0}</b><span>生效中</span></div>
    <div class="mini-stat"><b>${c.pending || 0}</b><span>等待防火墙同步</span></div>
    <div class="mini-stat"><b>${c.autoToday || 0}</b><span>今日自动封禁</span></div>
    <div class="mini-stat"><b>${c.failed || 0}</b><span>防火墙异常</span></div>
    <div class="mini-stat"><b>${c.total || 0}</b><span>累计记录</span></div>
    <div class="mini-stat"><b>${fw.ok === false ? '异常' : (fw.queued ? '待同步' : '正常')}</b><span>防火墙助手</span></div>`;
}

function renderIpBanRules(config) {
  const rules = config.rules || [];
  const windowChoices = [
    { value: 300, label: '5 分钟' },
    { value: 600, label: '10 分钟' },
    { value: 1800, label: '30 分钟' },
    { value: 3600, label: '60 分钟' },
    { value: 86400, label: '24 小时' }
  ];
  $('ipban-rules').innerHTML = rules.map(rule => `
    <div class="ipban-rule" data-rule-id="${esc(rule.id)}">
      <div class="ipban-rule-main">
        <div class="ipban-rule-title">
          <label class="chk" style="margin:0"><input type="checkbox" data-rule-enabled ${rule.enabled ? 'checked' : ''}> <b>${esc(rule.name)}</b></label>
          <span class="tag b">${esc(rule.id)}</span>
        </div>
        <div class="ipban-rule-desc">${esc(rule.description || '')}</div>
      </div>
      <div>
        <input type="number" min="1" max="10000" data-rule-threshold value="${esc(rule.threshold)}" inputmode="numeric">
        <div class="ipban-rule-unit">次失败</div>
      </div>
      <div>
        <select data-rule-window>
          ${windowChoices.map(w => `<option value="${w.value}" ${Number(rule.windowSeconds) === w.value ? 'selected' : ''}>${w.label}</option>`).join('')}
        </select>
        <div class="ipban-rule-unit">统计窗口</div>
      </div>
    </div>`).join('');
}

function renderIpBanConfig(data, force = false) {
  if (ipBanState.configRendered && !force) return;
  const config = data.config || {};
  const manualDuration = $('ipban-duration');
  const previousManualDuration = manualDuration.value;
  ipBanFillDurationSelect(manualDuration, data.durationChoices, previousManualDuration || null);
  if (!previousManualDuration) manualDuration.value = '10080';
  ipBanFillDurationSelect($('ipban-default-duration'), data.durationChoices, config.defaultDurationMinutes);
  $('ipban-auto-enabled').checked = !!config.autoBlockEnabled;
  $('ipban-geo-enabled').checked = config.geoEnabled !== false;
  $('ipban-whitelist').value = (config.whitelist || []).join('\n');
  renderIpBanRules(config);
  ipBanState.configDirty = false;
  ipBanState.configRendered = true;
}

function renderIpBanList(data) {
  const rows = data.bans || [];
  const tbody = $('ipban-tbody');
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="muted" style="text-align:center;padding:28px">暂无封禁记录</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map(r => {
    const source = IP_BAN_SOURCE_LABELS[r.source] || r.source || '未知';
    const actor = r.actor || '—';
    const reason = r.reason || '—';
    const canUnban = r.status === 'active';
    return `<tr>
      <td class="ipban-ip-cell"><b>${esc(r.ip)}</b><span class="ipban-geo">${esc(r.location || '未知归属地')}</span></td>
      <td>${ipBanStatusTag(r)}</td>
      <td><div><b>${esc(source)}</b></div><span class="ipban-geo">${esc(actor)}</span></td>
      <td class="ipban-reason">${esc(reason)}${r.ruleId ? `<span class="ipban-geo">规则：${esc(r.ruleId)}${r.hitCount ? ` · 命中 ${esc(r.hitCount)} 次` : ''}</span>` : ''}</td>
      <td>${esc(r.hitCount || 0)}</td>
      <td class="ipban-time">${esc(r.createdAtText || '—')}</td>
      <td class="ipban-time">${esc(r.expiresAtText || '永久')}</td>
      <td>${ipBanFirewallHtml(r)}</td>
      <td class="ipban-row-actions">${canUnban ? `<button class="btn ghost sm" data-ipban-unban="${esc(r.ip)}">解封</button>` : '<span class="muted">—</span>'}</td>
    </tr>`;
  }).join('');
}

function renderIpBan(data, forceConfig = false) {
  ipBanState.data = data;
  renderIpBanSummary(data);
  renderIpBanConfig(data, forceConfig);
  renderIpBanList(data);
}

async function loadIpBan(options = {}) {
  if (ipBanState.loading) return;
  ipBanState.loading = true;
  try {
    const data = await api('/admin/api/ip-ban/overview');
    if (!data.ok) {
      if (!options.silent) toast(data.message || data.error || 'IP 封禁数据加载失败', true);
      return;
    }
    renderIpBan(data, !!options.forceConfig);
  } catch (e) {
    if (!options.silent) toast('IP 封禁数据加载失败', true);
  } finally {
    ipBanState.loading = false;
  }
}

function collectIpBanConfig() {
  const rules = [...document.querySelectorAll('#ipban-rules [data-rule-id]')].map(row => ({
    id: row.dataset.ruleId,
    enabled: !!row.querySelector('[data-rule-enabled]')?.checked,
    threshold: Number(row.querySelector('[data-rule-threshold]')?.value || 0),
    windowSeconds: Number(row.querySelector('[data-rule-window]')?.value || 0)
  }));
  const whitelist = $('ipban-whitelist').value
    .split(/[\s,;，；]+/)
    .map(x => x.trim())
    .filter(Boolean);
  return {
    autoBlockEnabled: $('ipban-auto-enabled').checked,
    geoEnabled: $('ipban-geo-enabled').checked,
    defaultDurationMinutes: Number($('ipban-default-duration').value || 10080),
    whitelist,
    rules
  };
}

async function saveIpBanConfig() {
  const status = $('ipban-config-status');
  status.textContent = '保存中…';
  try {
    const res = await api('/admin/api/ip-ban/config', {
      method: 'POST',
      body: JSON.stringify(collectIpBanConfig())
    });
    if (!res.ok) {
      status.textContent = '';
      toast(res.message || res.error || '保存失败', true);
      return;
    }
    status.textContent = '已保存';
    toast('IP 封禁规则与白名单已保存');
    ipBanState.configDirty = false;
    await loadIpBan({ forceConfig: true });
    setTimeout(() => { if ($('ipban-config-status')) $('ipban-config-status').textContent = ''; }, 2500);
  } catch (e) {
    status.textContent = '';
    toast('保存失败', true);
  }
}

async function banIpFromForm() {
  const ip = $('ipban-ip').value.trim();
  if (!ip) {
    toast('请输入要封禁的 IP', true);
    return;
  }
  const payload = {
    ip,
    durationMinutes: Number($('ipban-duration').value || 10080),
    scope: $('ipban-scope').value,
    reason: $('ipban-reason').value.trim()
  };
  const status = $('ipban-manual-status');
  status.textContent = '提交中…';
  try {
    const res = await api('/admin/api/ip-ban/ban', { method: 'POST', body: JSON.stringify(payload) });
    if (!res.ok) {
      status.textContent = '';
      toast(res.message || res.error || '封禁失败', true);
      return;
    }
    status.textContent = res.duplicate ? '已更新现有封禁' : '已加入名单';
    toast(res.message || '封禁成功');
    $('ipban-ip').value = '';
    $('ipban-reason').value = '';
    await loadIpBan();
    setTimeout(() => { if ($('ipban-manual-status')) $('ipban-manual-status').textContent = ''; }, 2500);
  } catch (e) {
    status.textContent = '';
    toast('封禁失败', true);
  }
}

async function unbanIp(ip) {
  const ok = await uiConfirm(`确认解除 ${ip} 的封禁？防火墙规则会自动移除。`, {
    title: '解除 IP 封禁', okText: '确认解封', danger: false
  });
  if (!ok) return;
  const res = await api('/admin/api/ip-ban/unban', {
    method: 'POST',
    body: JSON.stringify({ ip })
  });
  if (!res.ok) {
    toast(res.message || res.error || '解封失败', true);
    return;
  }
  toast(res.message || '已解封');
  await loadIpBan();
}

async function reconcileIpBan() {
  const status = $('ipban-config-status');
  status.textContent = '同步中…';
  try {
    const res = await api('/admin/api/ip-ban/reconcile', { method: 'POST', body: '{}' });
    if (res.queued) {
      toast('名单已保存，等待 root 防火墙助手同步');
    } else if (res.ok) {
      toast(`防火墙同步完成：生效 ${res.applied || 0} 条，移除 ${res.removed || 0} 条`);
    } else {
      toast((res.errors && res.errors[0]) || res.message || '防火墙同步失败', true);
    }
    await loadIpBan();
  } catch (e) {
    toast('防火墙同步失败', true);
  } finally {
    status.textContent = '';
  }
}

function bindIpBanEvents() {
  $('ipban-ban-btn')?.addEventListener('click', banIpFromForm);
  $('ipban-refresh-btn')?.addEventListener('click', () => loadIpBan());
  $('ipban-save-config-btn')?.addEventListener('click', saveIpBanConfig);
  $('ipban-reconcile-btn')?.addEventListener('click', reconcileIpBan);
  $('ipban-ip')?.addEventListener('keydown', e => {
    if (e.key === 'Enter') banIpFromForm();
  });
  $('ipban-tbody')?.addEventListener('click', e => {
    const btn = e.target.closest?.('[data-ipban-unban]');
    if (btn) unbanIp(btn.dataset.ipbanUnban);
  });
  const configPane = $('users-pane-ipban');
  configPane?.addEventListener('input', e => {
    if (e.target.closest?.('#ipban-rules,#ipban-whitelist,#ipban-auto-enabled,#ipban-geo-enabled,#ipban-default-duration')) {
      ipBanState.configDirty = true;
    }
  });
  setInterval(() => {
    const pane = $('users-pane-ipban');
    if (pane && !pane.classList.contains('hidden') && !ipBanState.configDirty) {
      loadIpBan({ silent: true });
    }
  }, 30000);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bindIpBanEvents, { once: true });
} else {
  bindIpBanEvents();
}
