import {
  attachLightSurfaces,
  createSlidingContainer,
  initSegmentedControl,
  setToggleProgress,
  transitionTheme,
} from './motion.js';

/* ==================== Constants & Helpers ==================== */
const TAB_ORDER = ['wifi', 'debug', 'monitor', 'device'];
const TAB_META = {
  wifi: { eyebrow: 'WI-FI PROVISIONING', title: 'Wi-Fi 配置' },
  debug: { eyebrow: 'DEBUG INTEGRATION', title: '开始调试' },
  monitor: { eyebrow: 'LIVE TELEMETRY', title: '实时监控' },
  device: { eyebrow: 'ACCESS & DEVICE', title: '权限与设备' },
};

const COLOR_MAP = {
  '红': { cls: 'c-red', label: '红' },
  '绿': { cls: 'c-green', label: '绿' },
  '蓝': { cls: 'c-blue', label: '蓝' },
  '黄': { cls: 'c-yellow', label: '黄' },
};

const CSRF_TOKEN = document.querySelector('meta[name="rmlink-csrf"]')?.content || '';

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function utf8Bytes(text) {
  return new TextEncoder().encode(String(text)).length;
}

function fmtRate(bps) {
  if (bps === null || bps === undefined || Number.isNaN(bps)) return '0 B/s';
  if (bps < 1024) return `${Math.round(bps)} B/s`;
  if (bps < 1024 * 1024) return `${(bps / 1024).toFixed(1)} KB/s`;
  return `${(bps / (1024 * 1024)).toFixed(2)} MB/s`;
}

function fmtBytes(n) {
  if (n === null || n === undefined || Number.isNaN(n)) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function friendlyError(raw) {
  const text = String(raw || '');
  if (text.includes('busy/occupied by another process')) {
    return 'USB 接口正被其他调试程序占用，请关闭占用进程或切换 Wi-Fi 通道';
  }
  if (text.includes('TimeoutError')) {
    return '连接超时：请确认设备已上电且与电脑处于同一 2.4 GHz 网络';
  }
  return text;
}

function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

function bytesToBase64(bytes) {
  let binary = '';
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

/* ==================== API Client ==================== */
async function api(method, path, body = null) {
  const headers = { 'X-RMLink-CSRF': CSRF_TOKEN };
  const init = { method, headers, credentials: 'same-origin' };
  if (body !== null) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(`/web/api${path}`, init);
  let data = {};
  try {
    data = await resp.json();
  } catch {
    data = { error: `HTTP ${resp.status}` };
  }
  if (!resp.ok) {
    const err = new Error(data.error || `请求失败（HTTP ${resp.status}）`);
    err.status = resp.status;
    err.code = data.code || '';
    throw err;
  }
  return data;
}

/* ==================== Application State ==================== */
const state = {
  theme: localStorage.getItem('rmlink.theme') === 'light' ? 'light' : 'dark',
  status: null,
  selectedId: null,
  activeTab: 'wifi',
  popoverOpen: false,
  popoverManageMode: false,
  popoverSelected: new Set(),
  backendLost: false,
  hotspot: null,
  hotspotLoading: false,
  wifiCache: {},        // deviceId -> wifi status
  profilesCache: {},    // deviceId -> profiles response
  peersCache: {},       // deviceId -> peers response
  healthCache: {},      // deviceId -> health response
  firmwareCache: {},    // deviceId -> firmware info
  latestFwRelease: null,
  latestClientRelease: null,
  metrics: null,
  idleRssi: null,
  idleRssiAt: 0,
  idleRssiPending: false,
  history: [],          // [{rx, tx}] up to 60 points
  busyAction: false,
  panelRenderKey: '',
  activeModal: null,    // { kind, onClose }
  pairPollTimer: null,
  pairLedTimer: null,
  otaPollTimer: null,
  localOtaAbort: null,
  provisionPollTimer: null,
};

/* ==================== DOM References ==================== */
const $ = (id) => document.getElementById(id);

const dom = {
  deviceSwitcher: $('deviceSwitcher'),
  deviceSwitcherBtn: $('deviceSwitcherBtn'),
  switcherDot: $('switcherDot'),
  switcherName: $('switcherName'),
  switcherMeta: $('switcherMeta'),
  devicePopover: $('devicePopover'),
  popoverCount: $('popoverCount'),
  popoverList: $('popoverList'),
  popHeadNormalLeft: $('popHeadNormalLeft'),
  popHeadNormalRight: $('popHeadNormalRight'),
  popHeadManage: $('popHeadManage'),
  btnPopManage: $('btnPopManage'),
  btnPopPickOffline: $('btnPopPickOffline'),
  btnPopPickAll: $('btnPopPickAll'),
  btnPopDone: $('btnPopDone'),
  popFooterNormal: $('popFooterNormal'),
  popFooterManage: $('popFooterManage'),
  btnPopScan: $('btnPopScan'),
  btnPopAddIp: $('btnPopAddIp'),
  btnPopCancelManage: $('btnPopCancelManage'),
  btnPopDeleteSelected: $('btnPopDeleteSelected'),
  btnOpenUpdate: $('btnOpenUpdate'),
  updateDot: $('updateDot'),
  btnOpenService: $('btnOpenService'),
  serviceDot: $('serviceDot'),
  serviceBtnLabel: $('serviceBtnLabel'),
  themeToggle: $('themeToggle'),
  globalAlert: $('globalAlert'),
  globalAlertDot: $('globalAlertDot'),
  globalAlertText: $('globalAlertText'),
  globalAlertActions: $('globalAlertActions'),
  devTitle: $('devTitle'),
  devStatusBadge: $('devStatusBadge'),
  devStatusDot: $('devStatusDot'),
  devStatusText: $('devStatusText'),
  kvDeviceId: $('kvDeviceId'),
  btnCopyId: $('btnCopyId'),
  kvFirmware: $('kvFirmware'),
  kvIp: $('kvIp'),
  kvTransport: $('kvTransport'),
  kvSecurity: $('kvSecurity'),
  kvHostname: $('kvHostname'),
  transportBlock: $('transportBlock'),
  transportHint: $('transportHint'),
  transportSeg: $('transportSeg'),
  btnPrimaryAction: $('btnPrimaryAction'),
  primaryActionLabel: $('primaryActionLabel'),
  btnQuickScan: $('btnQuickScan'),
  connErrorBox: $('connErrorBox'),
  footFirmware: $('footFirmware'),
  btnFootFirmware: $('btnFootFirmware'),
  statSamplingBadge: $('statSamplingBadge'),
  statRx: $('statRx'),
  statTx: $('statTx'),
  statRssi: $('statRssi'),
  statMtu: $('statMtu'),
  statLosses: $('statLosses'),
  statSubs: $('statSubs'),
  panelEyebrow: $('panelEyebrow'),
  panelTitle: $('panelTitle'),
  mainTabBar: $('mainTabBar'),
  panelSliding: $('panelSliding'),
  panelContent: $('panelContent'),
  modalBackdrop: $('modalBackdrop'),
  modalDialog: $('modalDialog'),
  modalEyebrow: $('modalEyebrow'),
  modalTitle: $('modalTitle'),
  modalBody: $('modalBody'),
  modalFoot: $('modalFoot'),
  btnModalClose: $('btnModalClose'),
  toastStack: $('toastStack'),
};

/* ==================== Motion Controls ==================== */
const themeControl = initSegmentedControl(dom.themeToggle, (nextTheme) => {
  applyTheme(nextTheme, true);
});

const transportControl = initSegmentedControl(dom.transportSeg, (mode) => {
  handleTransportChange(mode);
});

const tabControl = initSegmentedControl(dom.mainTabBar, (nextTab) => {
  switchTab(nextTab);
});

const slidingPanel = createSlidingContainer(dom.panelSliding, dom.panelContent);

/* ==================== Toast & Clipboard ==================== */
function toast(message, tone = 'info', duration = 3400) {
  const el = document.createElement('div');
  el.className = 'toast';
  const dotCls = tone === 'ok' ? 'ok' : tone === 'err' ? 'err' : tone === 'warn' ? 'warn' : 'accent';
  el.innerHTML = `<span class="dot ${dotCls}"></span><span>${esc(message)}</span>`;
  dom.toastStack.appendChild(el);
  setTimeout(() => {
    el.classList.add('leaving');
    setTimeout(() => el.remove(), 210);
  }, duration);
}

async function copyText(text, label = '已复制到剪贴板') {
  try {
    await navigator.clipboard.writeText(text);
    toast(label, 'ok', 2200);
  } catch {
    const area = document.createElement('textarea');
    area.value = text;
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    document.execCommand('copy');
    area.remove();
    toast(label, 'ok', 2200);
  }
}

/* ==================== Theme ==================== */
function applyTheme(theme, animate = true) {
  state.theme = theme === 'light' ? 'light' : 'dark';
  localStorage.setItem('rmlink.theme', state.theme);
  const commit = () => {
    document.documentElement.dataset.theme = state.theme;
    themeControl.setValue(state.theme, animate);
  };
  if (animate) {
    transitionTheme(commit);
  } else {
    commit();
  }
  setTimeout(() => {
    if (state.activeTab === 'monitor') drawChart();
  }, 60);
}

/* ==================== Modal Manager ==================== */
function openModal({ eyebrow = 'DIALOG', title = '', bodyHtml = '', footHtml = '', wide = false, kind = 'generic', onClose = null }) {
  dom.modalEyebrow.textContent = eyebrow;
  dom.modalTitle.textContent = title;
  dom.modalBody.innerHTML = bodyHtml;
  dom.modalFoot.innerHTML = footHtml;
  dom.modalDialog.classList.toggle('wide', Boolean(wide));
  dom.modalBackdrop.classList.add('open');
  dom.modalBackdrop.setAttribute('aria-hidden', 'false');
  state.activeModal = { kind, onClose };
  attachLightSurfaces(dom.modalDialog);
}

async function closeModal(fromUser = true) {
  if (!state.activeModal) return;
  const current = state.activeModal;
  state.activeModal = null;
  if (state.pairPollTimer) { clearInterval(state.pairPollTimer); state.pairPollTimer = null; }
  if (state.pairLedTimer) { clearInterval(state.pairLedTimer); state.pairLedTimer = null; }
  if (state.otaPollTimer) { clearInterval(state.otaPollTimer); state.otaPollTimer = null; }
  dom.modalBackdrop.classList.remove('open');
  dom.modalBackdrop.setAttribute('aria-hidden', 'true');
  if (fromUser && typeof current.onClose === 'function') {
    await current.onClose();
  }
}

function confirmDialog({ eyebrow = 'CONFIRM', title, message, confirmLabel = '确认', danger = false }) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (val) => {
      if (settled) return;
      settled = true;
      closeModal(false);
      resolve(val);
    };
    openModal({
      eyebrow,
      title,
      kind: 'confirm',
      bodyHtml: `<p style="font-size:13px;color:var(--text-2);line-height:1.65;">${esc(message)}</p>`,
      footHtml: `
        <button type="button" class="btn light-surface" id="dlgCancel">取消</button>
        <button type="button" class="btn ${danger ? 'btn-danger' : 'btn-primary'} light-surface" id="dlgConfirm">${esc(confirmLabel)}</button>
      `,
      onClose: () => {
        if (!settled) { settled = true; resolve(false); }
      },
    });
    $('dlgCancel')?.addEventListener('click', () => done(false));
    $('dlgConfirm')?.addEventListener('click', () => done(true));
  });
}

/* ==================== Device Helpers ==================== */
function sortedDevices() {
  const list = [...(state.status?.devices || [])];
  const defaultId = state.status?.preferences?.default_device || null;
  list.sort((a, b) => {
    const score = (d) => (d.connected ? 4 : 0) + (d.device_id === defaultId ? 2 : 0) + (d.paired ? 1 : 0);
    const diff = score(b) - score(a);
    if (diff !== 0) return diff;
    return (a.alias || a.device_id).localeCompare(b.alias || b.device_id);
  });
  return list;
}

function currentDevice() {
  const devices = sortedDevices();
  if (!devices.length) {
    state.selectedId = null;
    return null;
  }
  const existing = devices.find((d) => d.device_id === state.selectedId);
  if (existing) return existing;
  const preferred = state.status?.preferences?.default_device;
  const connected = devices.find((d) => d.connected);
  const def = preferred ? devices.find((d) => d.device_id === preferred) : null;
  const chosen = connected || def || devices[0];
  state.selectedId = chosen.device_id;
  return chosen;
}

function deviceDisplayName(dev) {
  if (!dev) return '未发现设备';
  return dev.alias || dev.advertised_alias || dev.device_id;
}

function isDeviceBusy(dev) {
  if (!dev) return false;
  const openocd = state.status?.openocd;
  if (openocd?.active && openocd.device_id === dev.device_id) return true;
  if (dev.owner) return true;
  if (dev.board_link?.busy_flags) return true;
  return false;
}

function deviceRemovalMeta(dev) {
  if (!dev || !dev.paired) {
    return { removable: false, offline: false, reason: '未保存' };
  }
  const job = state.status?.ota_jobs?.[dev.device_id];
  if (job && !job.done) {
    return { removable: false, offline: false, reason: '升级中' };
  }
  if (state.status?.active_trials?.[dev.device_id]) {
    return { removable: false, offline: false, reason: '试连中' };
  }
  if (state.status?.pending_pairs?.[dev.device_id]) {
    return { removable: false, offline: false, reason: '配对中' };
  }
  if (isDeviceBusy(dev)) {
    return { removable: false, offline: false, reason: '占用中' };
  }
  const offline = !dev.connected && dev.availability !== 'idle';
  return { removable: true, offline, reason: '' };
}

function deviceStatusInfo(dev) {
  if (!dev) return { label: '无设备', tone: '' };
  const trial = state.status?.active_trials?.[dev.device_id];
  if (trial) return { label: `试连中 ${Math.ceil(trial.remaining_seconds)}s`, tone: 'accent' };
  const openocd = state.status?.openocd;
  if (openocd?.active && openocd.device_id === dev.device_id) return { label: 'OpenOCD 占用', tone: 'warn' };
  if (dev.owner) return { label: '调试占用', tone: 'warn' };
  if (dev.connected) return { label: '在线', tone: 'ok' };
  if (!dev.paired) {
    if (dev.security === 'pair_required') return { label: '需安全配对', tone: 'accent' };
    return { label: '待配对', tone: 'accent' };
  }
  if (dev.availability === 'idle') return { label: '空闲可接管', tone: 'warn' };
  return { label: '离线', tone: '' };
}

function primaryActionMeta(dev) {
  if (!dev) return { kind: 'scan', label: '扫描设备', primary: true, disabled: false };
  if (isDeviceBusy(dev)) return { kind: 'busy', label: '调试会话进行中', primary: false, disabled: true };
  if (!dev.paired) {
    const hasUsb = (dev.discovery_sources || []).includes('usb');
    if (hasUsb) return { kind: 'pair', label: 'USB 一键配对', primary: true, disabled: false };
    return { kind: 'pair', label: dev.security === 'pair_required' ? '开始无线安全配对' : '配对设备', primary: true, disabled: false };
  }
  if (dev.connected) return { kind: 'disconnect', label: '断开连接', primary: false, disabled: false };
  if (dev.availability === 'idle' && dev.security === 'authorized') {
    return { kind: 'takeover', label: '接管空闲设备', primary: true, disabled: false };
  }
  return { kind: 'connect', label: '连接设备', primary: true, disabled: false };
}

/* ==================== Data Loading ==================== */
async function refreshStatus({ loadExtras = false } = {}) {
  try {
    const prevId = state.selectedId;
    const data = await api('GET', '/status');
    state.status = data;
    state.backendLost = false;
    const dev = currentDevice();
    if (dev && dev.device_id !== prevId) {
      state.history = [];
      state.metrics = null;
      state.idleRssi = null;
    }
    renderTopbar();
    renderGlobalAlert();
    renderLeftRail();
    renderRightPanel(false);
    if (loadExtras && dev) {
      await loadTabExtras(dev, state.activeTab);
    }
  } catch (err) {
    if (err.status === 401) {
      state.backendLost = true;
      renderGlobalAlert('本地会话已失效，请重新运行 rmlink web 打开控制台。');
      return;
    }
    state.backendLost = true;
    renderGlobalAlert('无法连接本地 RMLink 后台服务，请检查服务是否已启动。');
  }
}

async function loadHotspot(force = false) {
  if (state.hotspotLoading && !force) return;
  state.hotspotLoading = true;
  try {
    state.hotspot = await api('GET', '/hotspot');
  } catch {
    state.hotspot = { supported: false, connected: false, message: '无法读取电脑热点状态' };
  } finally {
    state.hotspotLoading = false;
    if (state.activeTab === 'wifi') renderRightPanel(false);
  }
}

async function loadTabExtras(dev, tab) {
  if (!dev) return;
  const id = dev.device_id;
  if (tab === 'wifi') {
    if (!state.hotspot) loadHotspot();
    if (dev.connected || (dev.discovery_sources || []).includes('usb')) {
      try {
        const w = await api('GET', `/devices/${id}/wifi`);
        state.wifiCache[id] = w;
        if (w.connected && typeof w.rssi_dbm === 'number' && w.rssi_dbm < 0) {
          state.idleRssi = w.rssi_dbm;
          state.idleRssiAt = Date.now();
        }
      } catch {
        // Ignore transient offline error
      }
      if (dev.connected && dev.board_link?.profiles_supported) {
        try {
          state.profilesCache[id] = await api('GET', `/devices/${id}/wifi/profiles`);
        } catch {
          // Ignore when busy
        }
      }
      renderLeftStats();
      renderRightPanel(false);
    }
  } else if (tab === 'device') {
    if (dev.connected && dev.board_link?.authentication && !isDeviceBusy(dev)) {
      try {
        state.peersCache[id] = await api('GET', `/devices/${id}/peers`);
        renderRightPanel(false);
      } catch {
        // Ignore when busy
      }
    }
  } else if (tab === 'monitor') {
    if (dev.connected) {
      try {
        state.healthCache[id] = await api('GET', `/devices/${id}/health`);
        renderRightPanel(false);
      } catch {
        // Ignore
      }
    }
  }
}

async function pollMetrics() {
  const dev = currentDevice();
  if (!dev || !dev.connected || state.backendLost) {
    state.metrics = null;
    renderLeftStats();
    return;
  }
  try {
    const m = await api('GET', `/devices/${dev.device_id}/metrics`);
    state.metrics = m;
    const rx = m.rates?.rx_bps || 0;
    const tx = m.rates?.tx_bps || 0;
    state.history.push({ rx, tx });
    if (state.history.length > 60) state.history.shift();
    if (dev.active_transport === 'wifi' && !dev.owner && !state.idleRssiPending && Date.now() - state.idleRssiAt >= 2500) {
      state.idleRssiPending = true;
      const targetId = dev.device_id;
      api('GET', `/devices/${targetId}/wifi`)
        .then((w) => {
          state.wifiCache[targetId] = w;
          if (state.selectedId === targetId) {
            state.idleRssi = (w.connected && typeof w.rssi_dbm === 'number' && w.rssi_dbm < 0) ? w.rssi_dbm : null;
            state.idleRssiAt = Date.now();
            renderLeftStats();
          }
        })
        .catch(() => {})
        .finally(() => { state.idleRssiPending = false; });
    }
    renderLeftStats();
    if (state.activeTab === 'monitor') {
      updateMonitorLiveNodes();
      drawChart();
    }
  } catch {
    // Silent on transient poll error
  }
}

/* ==================== Topbar & Alert Rendering ==================== */
function renderTopbar() {
  const devices = sortedDevices();
  const dev = currentDevice();
  const info = deviceStatusInfo(dev);
  const defaultId = state.status?.preferences?.default_device || null;

  dom.switcherDot.className = `dot ${info.tone}`;
  if (dev) {
    dom.switcherName.textContent = deviceDisplayName(dev);
    const transportTag = dev.active_transport ? dev.active_transport.toUpperCase() : (dev.paired ? '离线' : '未配对');
    dom.switcherMeta.textContent = `· ${transportTag}`;
  } else {
    dom.switcherName.textContent = '未发现设备';
    dom.switcherMeta.textContent = '';
  }

  const removableList = devices.filter((d) => deviceRemovalMeta(d).removable);
  const removableIds = new Set(removableList.map((d) => d.device_id));
  const offlineIds = removableList.filter((d) => deviceRemovalMeta(d).offline).map((d) => d.device_id);
  for (const id of [...state.popoverSelected]) {
    if (!removableIds.has(id)) state.popoverSelected.delete(id);
  }
  if (state.popoverManageMode && !removableList.length) {
    state.popoverManageMode = false;
    state.popoverSelected.clear();
  }

  const managing = state.popoverManageMode;
  dom.popoverCount.textContent = `${devices.length} 台`;
  dom.popHeadNormalLeft.hidden = managing;
  dom.popHeadNormalRight.hidden = managing;
  dom.btnPopManage.hidden = !removableList.length;
  dom.popHeadManage.hidden = !managing;
  dom.popFooterNormal.hidden = managing;
  dom.popFooterManage.hidden = !managing;

  if (managing) {
    const selectedCount = state.popoverSelected.size;
    const allOfflinePicked = offlineIds.length > 0
      && state.popoverSelected.size === offlineIds.length
      && offlineIds.every((id) => state.popoverSelected.has(id));
    const allRemovablePicked = removableList.length > 0 && selectedCount === removableList.length;
    dom.btnPopPickOffline.textContent = offlineIds.length ? `选离线 (${offlineIds.length})` : '选离线';
    dom.btnPopPickOffline.disabled = !offlineIds.length;
    dom.btnPopPickOffline.classList.toggle('active', allOfflinePicked);
    dom.btnPopPickAll.textContent = allRemovablePicked ? '取消全选' : '全选';
    dom.btnPopPickAll.disabled = !removableList.length;
    dom.btnPopPickAll.classList.toggle('active', allRemovablePicked);
    dom.btnPopDeleteSelected.textContent = selectedCount ? `移除所选 (${selectedCount})` : '移除所选';
    dom.btnPopDeleteSelected.disabled = !selectedCount || state.busyAction;
  }

  const prevScroll = dom.popoverList.scrollTop;
  if (!devices.length) {
    dom.popoverList.innerHTML = `<div style="padding:16px 10px;text-align:center;color:var(--text-muted);font-size:12px;">暂无已发现设备，请点击下方扫描或插入 USB。</div>`;
  } else if (managing) {
    dom.popoverList.innerHTML = devices.map((d) => {
      const st = deviceStatusInfo(d);
      const rm = deviceRemovalMeta(d);
      const isDef = d.device_id === defaultId;
      const checked = rm.removable && state.popoverSelected.has(d.device_id);
      const tagText = rm.removable ? (d.active_transport ? d.active_transport.toUpperCase() : st.label) : rm.reason;
      const tagTone = !rm.removable ? (rm.reason === '未保存' ? '' : 'warn') : (st.tone === 'ok' ? 'ok' : st.tone === 'warn' ? 'warn' : '');
      return `
        <button type="button" class="pop-item ${checked ? 'checked' : ''} ${rm.removable ? '' : 'locked'}" data-toggle-remove="${esc(d.device_id)}" ${rm.removable ? '' : 'disabled'} role="menuitemcheckbox" aria-checked="${checked ? 'true' : 'false'}">
          <div class="pop-item-main">
            <span class="pop-check" aria-hidden="true">
              <svg viewBox="0 0 12 12" fill="none"><path d="M2.5 6.2 5 8.7 9.5 3.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
            </span>
            <div class="pop-item-info">
              <div class="pop-item-name">
                <span class="truncate">${esc(deviceDisplayName(d))}</span>
                ${isDef ? '<span class="tag-pill accent">默认</span>' : ''}
              </div>
              <div class="pop-item-sub mono truncate">${esc(d.device_id)} · v${esc(d.firmware || '?')}${d.address && d.address !== '0.0.0.0' ? ' · ' + esc(d.address) : ''}</div>
            </div>
          </div>
          <span class="pop-item-tag ${tagTone}">${esc(tagText)}</span>
        </button>
      `;
    }).join('');
  } else {
    dom.popoverList.innerHTML = devices.map((d) => {
      const st = deviceStatusInfo(d);
      const isSelected = d.device_id === dev?.device_id;
      const isDef = d.device_id === defaultId;
      const transport = d.active_transport ? d.active_transport.toUpperCase() : st.label;
      return `
        <button type="button" class="pop-item ${isSelected ? 'active' : ''}" data-select-device="${esc(d.device_id)}">
          <div class="pop-item-main">
            <span class="dot ${st.tone}"></span>
            <div class="pop-item-info">
              <div class="pop-item-name">
                <span class="truncate">${esc(deviceDisplayName(d))}</span>
                ${isDef ? '<span class="tag-pill accent">默认</span>' : ''}
              </div>
              <div class="pop-item-sub mono truncate">${esc(d.device_id)} · v${esc(d.firmware || '?')}${d.address && d.address !== '0.0.0.0' ? ' · ' + esc(d.address) : ''}</div>
            </div>
          </div>
          <span class="pop-item-tag ${st.tone === 'ok' ? 'ok' : st.tone === 'warn' ? 'warn' : ''}">${esc(transport)}</span>
        </button>
      `;
    }).join('');
  }
  dom.popoverList.scrollTop = prevScroll;

  dom.serviceDot.className = `dot ${state.backendLost ? 'err' : 'ok'}`;
  dom.serviceBtnLabel.textContent = state.status?.version ? `服务 v${state.status.version}` : '服务与诊断';
  dom.updateDot.hidden = !(
    state.latestClientRelease?.update_available
    || (state.latestFwRelease && dev && state.latestFwRelease.version !== dev.firmware)
  );
}

function renderGlobalAlert(overrideError = null) {
  if (overrideError) {
    dom.globalAlert.hidden = false;
    dom.globalAlert.className = 'alert-strip err';
    dom.globalAlertDot.className = 'dot err';
    dom.globalAlertText.textContent = overrideError;
    dom.globalAlertActions.innerHTML = `<button type="button" class="btn btn-xs" id="btnRetryStatus">重试连接</button>`;
    $('btnRetryStatus')?.addEventListener('click', () => refreshStatus({ loadExtras: true }));
    return;
  }

  const dev = currentDevice();
  const trial = dev ? state.status?.active_trials?.[dev.device_id] : null;
  if (trial) {
    dom.globalAlert.hidden = false;
    dom.globalAlert.className = 'alert-strip accent';
    dom.globalAlertDot.className = 'dot accent pulse';
    dom.globalAlertText.textContent = `正在试连新 Wi-Fi 网络，请在 ${Math.ceil(trial.remaining_seconds)} 秒内将本机接入同一网络以确认切换；超时将自动回滚原网络。`;
    dom.globalAlertActions.innerHTML = '';
    return;
  }

  const openocd = state.status?.openocd;
  if (openocd?.active && dev && openocd.device_id === dev.device_id) {
    dom.globalAlert.hidden = false;
    dom.globalAlert.className = 'alert-strip warn';
    dom.globalAlertDot.className = 'dot warn pulse';
    dom.globalAlertText.textContent = `OpenOCD 独占代理运行中（${openocd.host}:${openocd.port}），期间配置更改与断开操作已自动锁定。`;
    dom.globalAlertActions.innerHTML = `<button type="button" class="btn btn-xs" id="btnBannerStopOpenocd">停止代理</button>`;
    $('btnBannerStopOpenocd')?.addEventListener('click', stopOpenOcd);
    return;
  }

  if (dev?.owner) {
    dom.globalAlert.hidden = false;
    dom.globalAlert.className = 'alert-strip warn';
    dom.globalAlertDot.className = 'dot warn pulse';
    dom.globalAlertText.textContent = `当前设备正由调试会话占用（${dev.owner}），实时监控正常运行，破坏性管理操作已安全锁定。`;
    dom.globalAlertActions.innerHTML = '';
    return;
  }

  dom.globalAlert.hidden = true;
}

/* ==================== Left Rail Rendering ==================== */
function renderLeftRail() {
  const dev = currentDevice();
  const st = deviceStatusInfo(dev);

  dom.devTitle.textContent = deviceDisplayName(dev);
  dom.devStatusBadge.className = `status-badge ${st.tone}`;
  dom.devStatusDot.className = `dot ${st.tone}${st.tone === 'ok' ? '' : ''}`;
  dom.devStatusText.textContent = st.label;

  if (!dev) {
    dom.kvDeviceId.textContent = '—';
    dom.btnCopyId.hidden = true;
    dom.kvFirmware.textContent = '—';
    dom.kvIp.textContent = '—';
    dom.kvTransport.textContent = '—';
    dom.kvSecurity.textContent = '—';
    dom.kvHostname.textContent = '—';
    dom.footFirmware.textContent = '—';
    dom.transportBlock.style.opacity = '0.45';
    dom.transportSeg.querySelectorAll('.seg-opt').forEach((b) => { b.disabled = true; });
    dom.connErrorBox.hidden = true;
  } else {
    dom.kvDeviceId.textContent = dev.device_id;
    dom.btnCopyId.hidden = false;
    dom.kvFirmware.textContent = dev.firmware ? `v${dev.firmware}` : '—';
    dom.kvIp.textContent = (dev.address && dev.address !== '0.0.0.0') ? dev.address : '未获取';
    const act = dev.active_transport;
    dom.kvTransport.textContent = act === 'usb' ? 'USB 有线' : act === 'wifi' ? 'Wi-Fi 无线' : '未连接';
    const secLabel = dev.security === 'authorized' ? '安全已授权' : dev.security === 'pair_required' ? '需安全配对' : '兼容模式';
    dom.kvSecurity.textContent = secLabel;
    dom.kvHostname.textContent = dev.hostname || '—';
    dom.footFirmware.textContent = dev.firmware ? `v${dev.firmware}` : '—';

    const canSwitch = dev.paired && !isDeviceBusy(dev);
    dom.transportBlock.style.opacity = canSwitch ? '1' : '0.5';
    dom.transportSeg.querySelectorAll('.seg-opt').forEach((b) => { b.disabled = !canSwitch; });
    const pref = dev.preferred_transport || 'auto';
    transportControl.setValue(pref, false);
    dom.transportHint.textContent = pref === 'auto'
      ? '插入 USB 时自动优先有线'
      : pref === 'usb' ? '仅通过 USB&OTG 连接' : '仅通过 2.4 GHz Wi-Fi 连接';

    if (dev.connection_error && !dev.connected) {
      dom.connErrorBox.hidden = false;
      dom.connErrorBox.textContent = friendlyError(dev.connection_error);
    } else {
      dom.connErrorBox.hidden = true;
    }
  }

  const action = primaryActionMeta(dev);
  dom.btnPrimaryAction.disabled = state.busyAction || action.disabled;
  dom.btnPrimaryAction.classList.toggle('btn-primary', action.primary);
  dom.btnPrimaryAction.dataset.action = action.kind;
  dom.primaryActionLabel.textContent = action.label;

  renderLeftStats();
}

function renderLeftStats() {
  const dev = currentDevice();
  const m = state.metrics;
  const freshIdleRssi = (Date.now() - state.idleRssiAt <= 4500) ? state.idleRssi : null;
  let rssi = null;
  if (dev && dev.connected) {
    if (dev.owner) {
      rssi = (typeof m?.rssi_dbm === 'number' && m.rssi_dbm < 0) ? m.rssi_dbm : null;
    } else {
      rssi = (typeof m?.rssi_dbm === 'number' && m.rssi_dbm < 0) ? m.rssi_dbm : freshIdleRssi;
    }
  }

  if (!dev || !dev.connected) {
    dom.statSamplingBadge.textContent = '离线';
    dom.statRx.textContent = '0 B/s';
    dom.statTx.textContent = '0 B/s';
    dom.statRssi.textContent = '—';
    dom.statMtu.textContent = '—';
    dom.statLosses.textContent = '0';
    dom.statSubs.textContent = '0';
    return;
  }

  const subs = m?.subscriptions || [];
  dom.statSamplingBadge.textContent = subs.length ? `${subs.length} 路订阅` : (dev.owner ? '调试中' : '空闲');
  dom.statRx.textContent = fmtRate(m?.rates?.rx_bps);
  dom.statTx.textContent = fmtRate(m?.rates?.tx_bps);
  dom.statRssi.textContent = rssi !== null && rssi !== undefined ? `${rssi} dBm` : (dev.active_transport === 'usb' ? '有线 USB' : '—');
  dom.statMtu.textContent = dev.packet_size ? `${dev.packet_size} B` : '—';
  dom.statLosses.textContent = String(m?.link_losses ?? 0);
  dom.statSubs.textContent = String(subs.length);
}

/* ==================== Right Panel Tabs & Views ==================== */
function switchTab(nextTab) {
  if (!TAB_ORDER.includes(nextTab) || nextTab === state.activeTab) return;
  const prevIdx = TAB_ORDER.indexOf(state.activeTab);
  const nextIdx = TAB_ORDER.indexOf(nextTab);
  const direction = nextIdx > prevIdx ? 1 : -1;
  state.activeTab = nextTab;
  tabControl.setValue(nextTab, true);
  state.panelRenderKey = '';
  renderRightPanel(true, direction);
  const dev = currentDevice();
  if (dev) loadTabExtras(dev, nextTab);
}

function buildPanelRenderKey(dev) {
  if (!dev) return 'empty';
  const id = dev.device_id;
  return JSON.stringify({
    tab: state.activeTab,
    id,
    connected: dev.connected,
    paired: dev.paired,
    alias: dev.alias,
    alias_source: dev.alias_source,
    address: dev.address,
    transport: dev.active_transport,
    owner: dev.owner,
    fw: dev.firmware,
    link: dev.board_link,
    def: state.status?.preferences?.default_device === id,
    openocd: state.status?.openocd,
    trial: Boolean(state.status?.active_trials?.[id]),
    hotspot: state.activeTab === 'wifi' ? state.hotspot : null,
    wifi: state.activeTab === 'wifi' ? state.wifiCache[id] : null,
    profiles: state.activeTab === 'wifi' ? state.profilesCache[id] : null,
    peers: state.activeTab === 'device' ? state.peersCache[id] : null,
    health: state.activeTab === 'monitor' ? state.healthCache[id] : null,
  });
}

function renderRightPanel(animate = false, direction = 0) {
  const dev = currentDevice();
  if (!dev) {
    dom.panelEyebrow.textContent = 'SETUP GUIDE';
    dom.panelTitle.textContent = '首次连接引导';
    dom.mainTabBar.style.display = 'none';
  } else {
    const meta = TAB_META[state.activeTab];
    dom.panelEyebrow.textContent = meta.eyebrow;
    dom.panelTitle.textContent = meta.title;
    dom.mainTabBar.style.display = '';
    tabControl.setValue(state.activeTab, false);
  }

  const key = buildPanelRenderKey(dev);
  if (!animate && key === state.panelRenderKey) return;
  // Don't interrupt active typing inside alias input when polling in background
  if (!animate && dom.panelContent.contains(document.activeElement) && document.activeElement?.tagName === 'INPUT') {
    return;
  }
  state.panelRenderKey = key;

  const paint = () => {
    if (!dev) {
      dom.panelContent.innerHTML = renderEmptyGuide();
      bindEmptyGuideEvents();
    } else if (state.activeTab === 'wifi') {
      dom.panelContent.innerHTML = renderWifiTab(dev);
      bindWifiTabEvents(dev);
    } else if (state.activeTab === 'debug') {
      dom.panelContent.innerHTML = renderDebugTab(dev);
      bindDebugTabEvents(dev);
    } else if (state.activeTab === 'monitor') {
      dom.panelContent.innerHTML = renderMonitorTab(dev);
      bindMonitorTabEvents(dev);
      updateMonitorLiveNodes();
      requestAnimationFrame(() => drawChart());
    } else if (state.activeTab === 'device') {
      dom.panelContent.innerHTML = renderDeviceTab(dev);
      bindDeviceTabEvents(dev);
    }
    attachLightSurfaces(dom.panelContent);
  };

  if (animate && direction !== 0) {
    slidingPanel.swap(direction, paint);
  } else {
    paint();
  }
}

function renderEmptyGuide() {
  return `
    <div class="empty-guide">
      <h3>连接你的第一台 RMLink 探针</h3>
      <p>将探针的 <strong>USB&amp;OTG</strong> 接口插入电脑即可自动识别并免密授权，或确认设备与电脑已接入同一 2.4 GHz 局域网。</p>
      <div class="cta-row">
        <button type="button" class="btn btn-primary light-surface" id="btnGuideScan">立即扫描 USB 与局域网</button>
        <button type="button" class="btn light-surface" id="btnGuideIp">按 IPv4 地址添加</button>
      </div>
      <div class="guide-steps">
        <div class="guide-step">
          <div class="guide-num mono">01</div>
          <h4>USB 插入或局域网发现</h4>
          <p>首次使用推荐直插 USB&amp;OTG 接口，可立即完成设备授权与 Wi-Fi 配网。</p>
        </div>
        <div class="guide-step">
          <div class="guide-num mono">02</div>
          <h4>一键配置 2.4G 热点</h4>
          <p>若电脑已开启 Windows 2.4 GHz 移动热点，后台自动读取名称与密码直写探针。</p>
        </div>
        <div class="guide-step">
          <div class="guide-num mono">03</div>
          <h4>接入 Orbit 或 OpenOCD</h4>
          <p>配对完成后复制设备编号到 Orbit，或一键开启本地 OpenOCD 独占代理。</p>
        </div>
      </div>
    </div>
  `;
}

function bindEmptyGuideEvents() {
  $('btnGuideScan')?.addEventListener('click', runDiscoveryScan);
  $('btnGuideIp')?.addEventListener('click', openAddByIpModal);
}

/* -------------------- Tab 1: Wi-Fi -------------------- */
function renderWifiTab(dev) {
  const id = dev.device_id;
  const wifi = state.wifiCache[id];
  const prof = state.profilesCache[id];
  const hs = state.hotspot;
  const busy = isDeviceBusy(dev);
  const canUsb = (dev.discovery_sources || []).includes('usb') || dev.active_transport === 'usb';
  const canManage = dev.connected || canUsb;
  const wifiEnabled = wifi?.wifi_enabled ?? dev.board_link?.wifi_enabled ?? true;
  const toggleSupported = dev.board_link?.wifi_toggle_supported !== false;
  const profilesSupported = Boolean(dev.board_link?.profiles_supported);

  let hsHtml = '';
  if (hs?.connected && hs?.is_24g && hs?.ssid) {
    hsHtml = `
      <div class="hotspot-strip ready">
        <div class="hotspot-info">
          <span class="dot accent"></span>
          <div class="hotspot-text">检测到本机已开启 <strong>${esc(hs.band || '2.4 GHz')}</strong> 移动热点：<strong class="mono">${esc(hs.ssid)}</strong></div>
        </div>
        <div class="hotspot-actions">
          <button type="button" class="btn btn-sm light-surface" id="btnHotspotProvision" ${!canManage || busy ? 'disabled' : ''}>一键配置此热点</button>
        </div>
      </div>
    `;
  } else if (hs?.connected && !hs?.is_24g) {
    hsHtml = `
      <div class="hotspot-strip warn">
        <div class="hotspot-info">
          <span class="dot warn"></span>
          <div class="hotspot-text">本机热点 <strong class="mono">${esc(hs.ssid || '')}</strong> 当前为 <strong>${esc(hs.band || '5 GHz')}</strong>；ESP32-S3 仅支持 2.4 GHz，请在 Windows 移动热点设置中切换频段。</div>
        </div>
        <div class="hotspot-actions">
          <button type="button" class="btn btn-xs light-surface" id="btnRefreshHotspot">重新检测</button>
        </div>
      </div>
    `;
  } else {
    hsHtml = `
      <div class="hotspot-strip">
        <div class="hotspot-info">
          <span class="dot"></span>
          <div class="hotspot-text muted">${esc(hs?.message || '正在检测本机 Windows 2.4 GHz 移动热点...')}</div>
        </div>
        <div class="hotspot-actions">
          <button type="button" class="btn btn-xs light-surface" id="btnRefreshHotspot">检测热点</button>
        </div>
      </div>
    `;
  }

  const disconnectNotice = (prof?.last_disconnect_reason && prof.last_disconnect_reason !== 0)
    ? `<div class="inline-note warn" style="margin-top:10px;">上次 Wi-Fi 断开诊断：<strong>${esc(prof.last_disconnect_text || `原因码 ${prof.last_disconnect_reason}`)}</strong>（重试阶梯 #${esc(prof.retry_level ?? 0)}）</div>`
    : '';

  let profilesHtml = '';
  if (!canManage) {
    profilesHtml = `<div class="inline-note">设备当前离线，请连接设备或插入 USB&amp;OTG 接口以管理 Wi-Fi 网络。</div>`;
  } else if (profilesSupported && dev.connected) {
    const list = prof?.profiles || [];
    const rows = list.length ? list.map((p, idx) => `
      <div class="list-row">
        <div class="list-row-left">
          <span class="rank-badge mono">#${p.position}</span>
          <span class="row-name mono truncate">${esc(p.ssid)}</span>
          ${p.active ? '<span class="tag-pill ok">当前连接</span>' : ''}
        </div>
        <div class="row-actions">
          ${!p.active ? `<button type="button" class="btn btn-xs light-surface" data-prof-switch="${esc(p.ssid)}" ${busy ? 'disabled' : ''}>切换</button>` : ''}
          <button type="button" class="btn btn-xs light-surface" data-prof-move="${esc(p.ssid)}" data-pos="${p.position - 1}" ${idx === 0 || busy ? 'disabled' : ''} title="上移优先级">↑</button>
          <button type="button" class="btn btn-xs light-surface" data-prof-move="${esc(p.ssid)}" data-pos="${p.position + 1}" ${idx === list.length - 1 || busy ? 'disabled' : ''} title="下移优先级">↓</button>
          <button type="button" class="btn btn-xs light-surface" data-prof-edit="${esc(p.ssid)}" ${busy ? 'disabled' : ''}>改密</button>
          <button type="button" class="btn btn-xs btn-danger" data-prof-remove="${esc(p.ssid)}" ${busy ? 'disabled' : ''}>删除</button>
        </div>
      </div>
    `).join('') : `<div class="inline-note">设备尚未保存 Wi-Fi 配置，点击右上角「添加网络」或使用上方「一键配置此热点」。</div>`;

    profilesHtml = `
      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">已保存的 2.4 GHz 网络（${list.length}/8）</div>
            <div class="section-sub">支持多网络按优先级自动回连；无线切网自动开启 60 秒防失联试连保护</div>
          </div>
          <div class="row-actions">
            <button type="button" class="btn btn-sm light-surface" id="btnRefreshWifi">刷新</button>
            <button type="button" class="btn btn-sm btn-primary light-surface" id="btnAddWifi" ${busy || list.length >= 8 ? 'disabled' : ''}>+ 添加网络</button>
          </div>
        </div>
        <div class="row-list">${rows}</div>
        ${disconnectNotice}
      </div>
    `;
  } else {
    profilesHtml = `
      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">写入 2.4 GHz Wi-Fi 配置</div>
            <div class="section-sub">${dev.connected ? '当前固件使用单网络配网模式' : '通过 USB 通道直接向设备写入 Wi-Fi 参数'}</div>
          </div>
          <button type="button" class="btn btn-sm btn-primary light-surface" id="btnAddWifi" ${busy ? 'disabled' : ''}>手动配置 Wi-Fi</button>
        </div>
      </div>
    `;
  }

  return `
    <div class="stack">
      ${hsHtml}
      <div class="section-box">
        <div class="section-head" style="margin-bottom:0;">
          <div>
            <div class="section-title">板端 Wi-Fi 状态与射频开关</div>
            <div class="section-sub mono">
              ${wifi
                ? (wifi.connected
                  ? `已连接 · IP ${esc(wifi.ip)}${typeof wifi.rssi_dbm === 'number' && wifi.rssi_dbm < 0 ? ` · ${wifi.rssi_dbm} dBm` : ''}`
                  : (wifi.configured ? '已配置但尚未关联热点' : '尚未配置 Wi-Fi 参数'))
                : (dev.board_link?.wifi_connected ? `已连接 · IP ${esc(dev.address || '—')}` : '等待读取板端状态')}
            </div>
          </div>
          <div style="display:flex;align-items:center;gap:10px;">
            <span class="muted" style="font-size:12px;">${wifiEnabled ? 'Wi-Fi 已开启' : 'Wi-Fi 已关闭'}</span>
            <button type="button" class="spring-toggle" id="wifiPowerToggle" role="switch"
              aria-checked="${wifiEnabled ? 'true' : 'false'}"
              aria-label="板端 Wi-Fi 开关"
              ${!canManage || !toggleSupported || busy ? 'disabled' : ''}>
              <span class="spring-toggle-thumb"></span>
            </button>
          </div>
        </div>
      </div>
      ${profilesHtml}
    </div>
  `;
}

function bindWifiTabEvents(dev) {
  const toggle = $('wifiPowerToggle');
  if (toggle) {
    setToggleProgress(toggle, toggle.getAttribute('aria-checked') === 'true', false);
    toggle.addEventListener('click', async () => {
      const next = toggle.getAttribute('aria-checked') !== 'true';
      if (!next && dev.active_transport === 'wifi') {
        const ok = await confirmDialog({
          eyebrow: 'WI-FI RADIO',
          title: '确认关闭板端 Wi-Fi？',
          message: '当前正通过 Wi-Fi 连接设备，关闭后无线连接将立即断开（需要插入 USB 才能重新开启）。',
          confirmLabel: '关闭 Wi-Fi',
          danger: true,
        });
        if (!ok) return;
      }
      setToggleProgress(toggle, next, true);
      toggle.disabled = true;
      try {
        const res = await api('POST', `/devices/${dev.device_id}/wifi`, { enabled: next });
        toast(res.message || (next ? '已开启板端 Wi-Fi' : '已关闭板端 Wi-Fi'), 'ok');
        await refreshStatus({ loadExtras: true });
      } catch (err) {
        setToggleProgress(toggle, !next, true);
        toast(err.message, 'err');
      } finally {
        toggle.disabled = false;
      }
    });
  }

  $('btnRefreshHotspot')?.addEventListener('click', () => loadHotspot(true));
  $('btnHotspotProvision')?.addEventListener('click', () => openHotspotProvisionModal(dev));
  $('btnRefreshWifi')?.addEventListener('click', () => loadTabExtras(dev, 'wifi'));
  $('btnAddWifi')?.addEventListener('click', () => {
    const mode = (dev.connected && dev.board_link?.profiles_supported) ? 'add' : 'configure';
    openWifiFormModal(dev, { mode });
  });

  dom.panelContent.querySelectorAll('[data-prof-switch]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const ssid = btn.dataset.profSwitch;
      const isWifi = dev.active_transport === 'wifi';
      if (isWifi) {
        const ok = await confirmDialog({
          eyebrow: 'WI-FI SWITCH',
          title: `切换到「${ssid}」？`,
          message: '当前经由 Wi-Fi 连接，设备将尝试连接新网络并开启 60 秒试连保护；若本机未在 60 秒内重新连上，设备将自动切回原网络。',
          confirmLabel: '开始试连切换',
        });
        if (!ok) return;
      }
      btn.disabled = true;
      try {
        const res = await api('POST', `/devices/${dev.device_id}/wifi/profiles`, { action: 'switch', ssid });
        toast(res.message || `已切换到 ${ssid}`, 'ok', 4200);
        await refreshStatus({ loadExtras: true });
        if (!isWifi) startPostProvisionPoll(dev.device_id);
      } catch (err) {
        toast(err.message, 'err');
      } finally {
        btn.disabled = false;
      }
    });
  });

  dom.panelContent.querySelectorAll('[data-prof-move]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const ssid = btn.dataset.profMove;
      const position = Number(btn.dataset.pos);
      btn.disabled = true;
      try {
        await api('POST', `/devices/${dev.device_id}/wifi/profiles`, { action: 'priority', ssid, position });
        toast(`已调整「${ssid}」优先级为 #${position}`, 'ok', 2200);
        await loadTabExtras(dev, 'wifi');
      } catch (err) {
        toast(err.message, 'err');
      } finally {
        btn.disabled = false;
      }
    });
  });

  dom.panelContent.querySelectorAll('[data-prof-edit]').forEach((btn) => {
    btn.addEventListener('click', () => openWifiFormModal(dev, { mode: 'edit', ssid: btn.dataset.profEdit }));
  });

  dom.panelContent.querySelectorAll('[data-prof-remove]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const ssid = btn.dataset.profRemove;
      const ok = await confirmDialog({
        eyebrow: 'REMOVE WI-FI',
        title: `删除已保存网络「${ssid}」？`,
        message: '删除后设备将不再自动回连该网络。无线模式下无法删除当前正在使用的网络。',
        confirmLabel: '确认删除',
        danger: true,
      });
      if (!ok) return;
      try {
        await api('POST', `/devices/${dev.device_id}/wifi/profiles`, { action: 'remove', ssid });
        toast(`已删除网络「${ssid}」`, 'ok');
        await loadTabExtras(dev, 'wifi');
      } catch (err) {
        toast(err.message, 'err');
      }
    });
  });
}

/* -------------------- Tab 2: Debug Integration -------------------- */
function renderDebugTab(dev) {
  const apiPort = state.status?.api_port || 3243;
  const openocd = state.status?.openocd || { active: false, host: '127.0.0.1', port: 3241 };
  const activeHere = openocd.active && openocd.device_id === dev.device_id;
  const activeElsewhere = openocd.active && openocd.device_id !== dev.device_id;

  const orbitSnippet = JSON.stringify({
    name: `Orbit RMLink (${deviceDisplayName(dev)})`,
    type: 'orbit',
    request: 'attach',
    probe: 'rmlink',
    rmlinkDeviceId: dev.device_id,
    rmlinkApiPort: apiPort,
  }, null, 2);

  const openocdSnippet = [
    'adapter driver cmsis-dap',
    'cmsis-dap backend tcp',
    `cmsis-dap tcp host ${openocd.host || '127.0.0.1'}`,
    `cmsis-dap tcp port ${openocd.port || 3241}`,
  ].join('\n');

  return `
    <div class="stack">
      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">Orbit 高速增强调试 <span class="tag-pill ok" style="margin-left:6px;">推荐</span></div>
            <div class="section-sub">直连本地 RMLink 服务（127.0.0.1:${apiPort}），支持实时内存波形、RTT 流与硬件加速烧录</div>
          </div>
          <div class="row-actions">
            <button type="button" class="btn btn-sm light-surface" id="btnCopyOrbitId">复制设备编号</button>
            <button type="button" class="btn btn-sm btn-primary light-surface" id="btnCopyOrbitJson">复制配置</button>
          </div>
        </div>
        <div class="code-block" id="orbitSnippetBox">${esc(orbitSnippet)}</div>
      </div>

      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">OpenOCD 标准 CMSIS-DAP 独占代理</div>
            <div class="section-sub">在本地监听 <span class="mono">127.0.0.1:3241</span> 供 OpenOCD 接入；启动后独占目标，120 秒无连接自动关闭</div>
          </div>
          <div class="row-actions">
            <span class="status-badge ${activeHere ? 'ok' : ''}">
              <span class="dot ${activeHere ? 'ok pulse' : ''}"></span>
              <span>${activeHere ? '代理运行中' : activeElsewhere ? '另一设备占用' : '未启动'}</span>
            </span>
            ${activeHere
              ? `<button type="button" class="btn btn-sm btn-danger" id="btnToggleOpenocd">停止代理</button>`
              : `<button type="button" class="btn btn-sm btn-primary light-surface" id="btnToggleOpenocd" ${!dev.connected || activeElsewhere || dev.owner ? 'disabled' : ''}>启动独占代理</button>`
            }
          </div>
        </div>
        <div class="code-block">${esc(openocdSnippet)}</div>
        <div style="display:flex;justify-content:flex-end;margin-top:10px;">
          <button type="button" class="btn btn-xs light-surface" id="btnCopyOpenocd">复制 OpenOCD 配置</button>
        </div>
      </div>
    </div>
  `;
}

function bindDebugTabEvents(dev) {
  $('btnCopyOrbitId')?.addEventListener('click', () => copyText(dev.device_id, '已复制设备编号'));
  $('btnCopyOrbitJson')?.addEventListener('click', () => copyText($('orbitSnippetBox').textContent, '已复制 Orbit 配置'));
  $('btnCopyOpenocd')?.addEventListener('click', () => {
    const openocd = state.status?.openocd || { host: '127.0.0.1', port: 3241 };
    const text = `adapter driver cmsis-dap\ncmsis-dap backend tcp\ncmsis-dap tcp host ${openocd.host || '127.0.0.1'}\ncmsis-dap tcp port ${openocd.port || 3241}`;
    copyText(text, '已复制 OpenOCD 配置');
  });
  $('btnToggleOpenocd')?.addEventListener('click', async () => {
    const openocd = state.status?.openocd;
    if (openocd?.active && openocd.device_id === dev.device_id) {
      await stopOpenOcd();
    } else {
      try {
        const res = await api('POST', '/openocd', { device_id: dev.device_id });
        toast(`OpenOCD 代理已监听 ${res.host}:${res.port}`, 'ok');
        await refreshStatus();
      } catch (err) {
        toast(err.message, 'err');
      }
    }
  });
}

async function stopOpenOcd() {
  try {
    await api('DELETE', '/openocd');
    toast('已停止 OpenOCD 本地代理', 'ok');
    await refreshStatus();
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* -------------------- Tab 3: Live Telemetry -------------------- */
function renderMonitorTab(dev) {
  const health = state.healthCache[dev.device_id];
  const healthSummary = health && health.connected
    ? `
      <div class="kv-grid" style="margin-bottom:0;">
        <div class="kv-item"><span class="kv-label">固件诊断协议</span><span class="kv-val mono">${health.supported ? '已支持' : '未提供'}</span></div>
        <div class="kv-item"><span class="kv-label">读超时恢复</span><span class="kv-val mono">${esc(health.read_deadline_recovery?.recovered ?? 0)} 次</span></div>
        <div class="kv-item"><span class="kv-label">总线故障恢复</span><span class="kv-val mono">${esc(health.read_fault_recovery?.recovered ?? 0)} 次</span></div>
        <div class="kv-item"><span class="kv-label">捕获流溢出</span><span class="kv-val mono">${esc(health.capture_stream?.dropped_frames ?? 0)} 帧</span></div>
      </div>
    `
    : `<div class="inline-note" style="margin-top:0;">${dev.connected ? '点击右上角「刷新健康」查询板端固件健康快照。' : '设备离线，连接后自动采集实时链路速率。'}</div>`;

  return `
    <div class="stack">
      <div class="metrics-grid">
        <div class="metric-tile">
          <div class="metric-tile-label">实时接收 (RX)</div>
          <div class="metric-tile-val mono" id="monRx">0 B/s</div>
        </div>
        <div class="metric-tile">
          <div class="metric-tile-label">实时发送 (TX)</div>
          <div class="metric-tile-val mono" id="monTx">0 B/s</div>
        </div>
        <div class="metric-tile">
          <div class="metric-tile-label">累计流量 (RX / TX)</div>
          <div class="metric-tile-val mono" id="monTotal">0 B / 0 B</div>
        </div>
        <div class="metric-tile">
          <div class="metric-tile-label">最近批处理延迟</div>
          <div class="metric-tile-val mono" id="monLatency">—</div>
        </div>
      </div>

      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">链路吞吐趋势（最近 60 秒）</div>
            <div class="section-sub">被动读取主机端流量计数，绝不抢占 SWD 目标控制权</div>
          </div>
          <div class="chart-legend">
            <span class="legend-item"><span class="legend-swatch" style="background:var(--accent)"></span>RX 接收</span>
            <span class="legend-item"><span class="legend-swatch" style="background:var(--ok)"></span>TX 发送</span>
          </div>
        </div>
        <div class="chart-wrap">
          <canvas id="telemetryCanvas"></canvas>
        </div>
      </div>

      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">活动数据订阅</div>
            <div class="section-sub">由 Orbit 或 SDK 创建的实时采样流（Memory Series / Snapshot / RTT）</div>
          </div>
        </div>
        <div id="monSubsWrap"></div>
      </div>

      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">板端硬件健康快照</div>
            <div class="section-sub">读取固件内部恢复计数与流式缓冲诊断</div>
          </div>
          <button type="button" class="btn btn-xs light-surface" id="btnRefreshHealth" ${!dev.connected ? 'disabled' : ''}>刷新健康</button>
        </div>
        ${healthSummary}
      </div>
    </div>
  `;
}

function bindMonitorTabEvents(dev) {
  $('btnRefreshHealth')?.addEventListener('click', () => loadTabExtras(dev, 'monitor'));
}

function updateMonitorLiveNodes() {
  const m = state.metrics;
  const rxEl = $('monRx');
  if (!rxEl) return;
  rxEl.textContent = fmtRate(m?.rates?.rx_bps);
  $('monTx').textContent = fmtRate(m?.rates?.tx_bps);
  const rxB = m?.traffic?.rx_bytes ?? 0;
  const txB = m?.traffic?.tx_bytes ?? 0;
  $('monTotal').textContent = `${fmtBytes(rxB)} / ${fmtBytes(txB)}`;
  const lat = m?.traffic?.last_batch_ms;
  $('monLatency').textContent = typeof lat === 'number' ? `${lat.toFixed(2)} ms` : '—';

  const subsWrap = $('monSubsWrap');
  if (!subsWrap) return;
  const subs = m?.subscriptions || [];
  if (!subs.length) {
    subsWrap.innerHTML = `<div class="muted" style="font-size:12px;padding:6px 0;">当前无活动订阅。在 Orbit 中启动 Timeline / Watch / RTT 监控后将实时显示。</div>`;
  } else {
    subsWrap.innerHTML = `
      <table class="data-table">
        <thead>
          <tr><th>ID</th><th>类型</th><th>目标频率</th><th>字段数</th><th>实测帧率</th><th>丢帧</th></tr>
        </thead>
        <tbody>
          ${subs.map((s) => {
            let obsHz = typeof s.hz === 'number' ? s.hz : null;
            if (obsHz === null && typeof s.frames === 'number' && s.frames > 1 && s.last_us > s.first_us) {
              obsHz = ((s.frames - 1) * 1e6) / (s.last_us - s.first_us);
            }
            const dropped = s.dropped ?? s.board_status?.dropped ?? 0;
            return `
            <tr>
              <td class="mono">#${esc(s.subscription_id)}</td>
              <td class="mono">${esc(s.kind)}</td>
              <td class="mono">${s.requested_hz ? `${Math.round(s.requested_hz)} Hz` : '—'}</td>
              <td class="mono">${esc(s.field_count ?? 0)}</td>
              <td class="mono">${obsHz !== null ? `${obsHz.toFixed(1)} Hz` : '—'}</td>
              <td class="mono">${esc(dropped)}</td>
            </tr>
          `;
          }).join('')}
        </tbody>
      </table>
    `;
  }
}

function niceRateCeiling(rawMax) {
  const target = Math.max(1536, rawMax * 1.15);
  const unit = target >= 1024 * 1024 ? 1024 * 1024 : 1024;
  const scaled = target / unit;
  const steps = [1.5, 3, 6, 9, 15, 30, 45, 60, 90, 120, 150, 180, 240, 300, 450, 600, 900];
  for (const s of steps) {
    if (scaled <= s) return s * unit;
  }
  const mag = 10 ** Math.floor(Math.log10(scaled));
  return Math.ceil(scaled / (3 * mag)) * 3 * mag * unit;
}

function drawChart() {
  const canvas = $('telemetryCanvas');
  if (!canvas) return;
  const rect = canvas.getBoundingClientRect();
  if (rect.width < 10 || rect.height < 10) return;
  const dpr = window.devicePixelRatio || 1;
  const w = Math.round(rect.width * dpr);
  const h = Math.round(rect.height * dpr);
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  const ctx = canvas.getContext('2d');
  ctx.save();
  ctx.scale(dpr, dpr);
  const cw = rect.width;
  const ch = rect.height;
  ctx.clearRect(0, 0, cw, ch);

  const cs = getComputedStyle(document.documentElement);
  const gridColor = cs.getPropertyValue('--chart-grid').trim() || 'rgba(255,255,255,0.06)';
  const labelColor = cs.getPropertyValue('--text-muted').trim() || '#7e7e8a';
  const rxColor = cs.getPropertyValue('--accent').trim() || '#3b82f6';
  const txColor = cs.getPropertyValue('--ok').trim() || '#22c55e';

  const pts = state.history;
  let peak = 0;
  for (const p of pts) {
    if (p.rx > peak) peak = p.rx;
    if (p.tx > peak) peak = p.tx;
  }
  const maxVal = niceRateCeiling(peak);

  ctx.font = '11px "JetBrains Mono", Consolas, monospace';
  const ticks = [0, 1, 2, 3].map((i) => ({
    ratio: i / 3,
    label: fmtRate(maxVal * (1 - i / 3)),
  }));
  let maxLabelW = 0;
  for (const t of ticks) {
    const tw = ctx.measureText(t.label).width;
    if (tw > maxLabelW) maxLabelW = tw;
  }

  const padL = Math.max(66, Math.ceil(maxLabelW) + 14);
  const padR = 10;
  const padT = 12;
  const padB = 22;
  const pw = cw - padL - padR;
  const ph = ch - padT - padB;

  // Grid & Y labels
  ctx.strokeStyle = gridColor;
  ctx.lineWidth = 1;
  ctx.fillStyle = labelColor;
  ctx.textAlign = 'right';
  ctx.textBaseline = 'middle';
  for (const t of ticks) {
    const y = padT + ph * t.ratio;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + pw, y);
    ctx.stroke();
    ctx.fillText(t.label, padL - 8, y);
  }

  // X ticks
  ctx.textAlign = 'left';
  ctx.textBaseline = 'top';
  ctx.fillText('60s 前', padL, padT + ph + 6);
  ctx.textAlign = 'right';
  ctx.fillText('现在', padL + pw, padT + ph + 6);

  function plotSeries(key, color, fillAlpha) {
    if (!pts.length) return;
    const n = 60;
    const offset = n - pts.length;
    ctx.beginPath();
    pts.forEach((p, idx) => {
      const x = padL + ((offset + idx) / (n - 1)) * pw;
      const y = padT + ph - (Math.min(maxVal, p[key]) / maxVal) * ph;
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    ctx.lineJoin = 'round';
    ctx.stroke();

    const lastX = padL + pw;
    const firstX = padL + (offset / (n - 1)) * pw;
    ctx.lineTo(lastX, padT + ph);
    ctx.lineTo(firstX, padT + ph);
    ctx.closePath();
    ctx.globalAlpha = fillAlpha;
    ctx.fillStyle = color;
    ctx.fill();
    ctx.globalAlpha = 1;
  }

  plotSeries('rx', rxColor, 0.14);
  plotSeries('tx', txColor, 0.1);
  ctx.restore();
}

/* -------------------- Tab 4: Access & Device -------------------- */
function renderDeviceTab(dev) {
  const id = dev.device_id;
  const busy = isDeviceBusy(dev);
  const isDefault = state.status?.preferences?.default_device === id;
  const peersData = state.peersCache[id];
  const isAuth = Boolean(dev.board_link?.authentication);
  const isUsb = dev.active_transport === 'usb';

  let peersHtml = '';
  if (!isAuth) {
    peersHtml = `<div class="inline-note" style="margin-top:0;">当前设备固件未启用 0.4.0 多机安全授权管理。</div>`;
  } else if (!dev.connected) {
    peersHtml = `<div class="inline-note" style="margin-top:0;">设备离线，连接后可查看并管理已授权电脑列表。</div>`;
  } else {
    const peers = peersData?.peers || [];
    const currentPeer = peersData?.current || null;
    const rows = peers.length ? peers.map((peer) => {
      const isMe = peer === currentPeer;
      return `
        <div class="list-row">
          <div class="list-row-left">
            <span class="dot ${isMe ? 'ok' : 'accent'}"></span>
            <span class="row-name mono">${esc(peer)}</span>
            ${isMe ? '<span class="tag-pill ok">本机</span>' : ''}
          </div>
          <div class="row-actions">
            <button type="button" class="btn btn-xs btn-danger" data-revoke-peer="${esc(peer)}" data-is-me="${isMe ? '1' : '0'}" ${busy ? 'disabled' : ''}>撤销授权</button>
          </div>
        </div>
      `;
    }).join('') : `<div class="muted" style="font-size:12px;">暂无已加载的授权记录，请点击刷新。</div>`;

    peersHtml = `
      <div class="row-list">${rows}</div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:12px;flex-wrap:wrap;">
        <span class="muted" style="font-size:12px;">清空全部授权必须通过有线 USB 执行，防止远程将自己锁在设备外。</span>
        <button type="button" class="btn btn-xs btn-danger" id="btnClearPeers" ${!isUsb || busy ? 'disabled' : ''}>通过 USB 清空全部授权</button>
      </div>
    `;
  }

  return `
    <div class="stack">
      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">设备别名（同步至板端 Flash）</div>
            <div class="section-sub">最多 32 个字符；当前来源：${dev.alias_source === 'flash' ? '板端 Flash' : dev.alias_source === 'advertisement' ? '局域网广播' : '本地缓存'}</div>
          </div>
          ${dev.paired ? `
            <button type="button" class="btn btn-xs ${isDefault ? '' : 'light-surface'}" id="btnSetDefault" ${isDefault ? 'disabled' : ''}>
              ${isDefault ? '★ 已为默认设备' : '设为默认设备'}
            </button>
          ` : ''}
        </div>
        <div class="form-row">
          <input type="text" class="input" id="aliasInput" maxlength="32" value="${esc(dev.alias || '')}" placeholder="输入易识别的别名，如：英雄底盘-RMLink" ${!dev.paired || busy ? 'disabled' : ''} />
          <button type="button" class="btn btn-primary light-surface" id="btnSaveAlias" ${!dev.paired || busy ? 'disabled' : ''}>保存</button>
          <button type="button" class="btn light-surface" id="btnClearAlias" ${!dev.paired || busy || !dev.alias ? 'disabled' : ''}>清除</button>
        </div>
      </div>

      <div class="section-box">
        <div class="section-head">
          <div>
            <div class="section-title">已授权电脑（最多 8 台）</div>
            <div class="section-sub">每台经 USB 或十色灯序安全配对的电脑都会在此记录独立凭据</div>
          </div>
          <button type="button" class="btn btn-xs light-surface" id="btnRefreshPeers" ${!dev.connected || !isAuth || busy ? 'disabled' : ''}>刷新列表</button>
        </div>
        ${peersHtml}
      </div>

      ${dev.paired ? `
        <div class="section-box" style="border-color:rgba(239,68,68,0.22);">
          <div class="section-head" style="margin-bottom:0;">
            <div>
              <div class="section-title">取消本机配对（Unpair）</div>
              <div class="section-sub">清除本机保存的设备配对记录与凭据；不会擦除设备内已保存的 Wi-Fi 网络</div>
            </div>
            <button type="button" class="btn btn-sm btn-danger" id="btnUnpairDevice" ${busy ? 'disabled' : ''}>取消配对</button>
          </div>
        </div>
      ` : ''}
    </div>
  `;
}

function bindDeviceTabEvents(dev) {
  $('btnSetDefault')?.addEventListener('click', async () => {
    try {
      await api('POST', '/preferences', { default_device: dev.device_id });
      toast(`已将「${deviceDisplayName(dev)}」设为默认设备`, 'ok');
      await refreshStatus();
    } catch (err) {
      toast(err.message, 'err');
    }
  });

  const saveAlias = async (val) => {
    try {
      await api('POST', '/alias', { device_id: dev.device_id, alias: val });
      toast(val ? `设备别名已保存为「${val}」` : '已清除设备别名', 'ok');
      await refreshStatus();
    } catch (err) {
      toast(err.message, 'err');
    }
  };

  $('btnSaveAlias')?.addEventListener('click', () => {
    const val = ($('aliasInput')?.value || '').trim();
    saveAlias(val);
  });
  $('btnClearAlias')?.addEventListener('click', () => saveAlias(''));
  $('btnRefreshPeers')?.addEventListener('click', () => loadTabExtras(dev, 'device'));

  dom.panelContent.querySelectorAll('[data-revoke-peer]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const peer = btn.dataset.revokePeer;
      const isMe = btn.dataset.isMe === '1';
      const ok = await confirmDialog({
        eyebrow: 'REVOKE PEER',
        title: isMe ? '撤销本机授权？' : `撤销电脑 ${peer} 的授权？`,
        message: isMe
          ? '撤销本机授权后，无线连接将立即失效，后续需要重新配对才能再次无线连接。'
          : '撤销后该电脑将无法通过局域网连接此探针，需要重新配对。',
        confirmLabel: '撤销授权',
        danger: true,
      });
      if (!ok) return;
      try {
        await api('POST', `/devices/${dev.device_id}/peers`, { action: 'revoke', peer });
        toast(`已撤销授权 ${peer}`, 'ok');
        await refreshStatus({ loadExtras: true });
      } catch (err) {
        toast(err.message, 'err');
      }
    });
  });

  $('btnClearPeers')?.addEventListener('click', async () => {
    const ok = await confirmDialog({
      eyebrow: 'CLEAR ALL PEERS',
      title: '通过 USB 清空全部已授权电脑？',
      message: '此操作会从探针 Flash 中删除所有电脑的安全配对凭据。所有电脑后续均需重新通过 USB 或十色灯序配对。',
      confirmLabel: '确认清空全部',
      danger: true,
    });
    if (!ok) return;
    try {
      await api('POST', `/devices/${dev.device_id}/peers`, { action: 'clear' });
      toast('已清空全部电脑授权', 'ok');
      await refreshStatus({ loadExtras: true });
    } catch (err) {
      toast(err.message, 'err');
    }
  });

  $('btnUnpairDevice')?.addEventListener('click', async () => {
    const ok = await confirmDialog({
      eyebrow: 'UNPAIR DEVICE',
      title: `取消配对「${deviceDisplayName(dev)}」？`,
      message: '将断开连接并移除本机保存的配对信息。设备内的 Wi-Fi 与别名不会被擦除。',
      confirmLabel: '取消配对',
      danger: true,
    });
    if (!ok) return;
    try {
      await api('POST', '/unpair', { device_id: dev.device_id });
      toast('已取消设备配对', 'ok');
      await refreshStatus({ loadExtras: true });
    } catch (err) {
      toast(err.message, 'err');
    }
  });
}

/* ==================== Core Actions ==================== */
async function runDiscoveryScan() {
  state.busyAction = true;
  renderLeftRail();
  try {
    const res = await api('POST', '/discover', {});
    const count = res.devices?.length ?? 0;
    toast(`扫描完成，发现 ${count} 台设备`, 'ok', 2400);
    await refreshStatus({ loadExtras: true });
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    state.busyAction = false;
    renderLeftRail();
  }
}

async function handleTransportChange(mode) {
  const dev = currentDevice();
  if (!dev || !dev.paired || isDeviceBusy(dev)) return;
  transportControl.setValue(mode, true);
  try {
    const res = await api('POST', '/transport', { device_id: dev.device_id, transport: mode, connect: true });
    const label = mode === 'auto' ? '自动（USB 优先）' : mode === 'usb' ? '仅 USB' : '仅 Wi-Fi';
    toast(res.connected ? `已切换为 ${label}` : `已设为 ${label}，正在尝试连接`, res.connected ? 'ok' : 'warn');
    await refreshStatus({ loadExtras: true });
  } catch (err) {
    toast(err.message, 'err');
    await refreshStatus();
  }
}

async function handlePrimaryAction() {
  const dev = currentDevice();
  const kind = dom.btnPrimaryAction.dataset.action;
  if (kind === 'scan' || !dev) {
    await runDiscoveryScan();
    return;
  }
  state.busyAction = true;
  renderLeftRail();
  try {
    if (kind === 'connect') {
      const res = await api('POST', '/connect', { device_id: dev.device_id });
      toast(res.connected ? '设备已连接' : (friendlyError(res.error) || '连接未成功'), res.connected ? 'ok' : 'warn');
    } else if (kind === 'takeover') {
      await api('POST', '/connect', { device_id: dev.device_id, takeover: true });
      toast('已成功接管空闲设备', 'ok');
    } else if (kind === 'disconnect') {
      await api('POST', '/disconnect', { device_id: dev.device_id });
      toast('已断开设备连接并暂停自动重连', 'info');
    } else if (kind === 'pair') {
      const res = await api('POST', '/pair', { device_id: dev.device_id });
      if (res.state === 'waiting') {
        state.busyAction = false;
        renderLeftRail();
        openPairingModal(dev, res);
        return;
      }
      toast('设备配对成功', 'ok');
    }
    await refreshStatus({ loadExtras: true });
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    state.busyAction = false;
    renderLeftRail();
  }
}

function startPostProvisionPoll(deviceId) {
  if (state.provisionPollTimer) clearInterval(state.provisionPollTimer);
  let attempts = 0;
  state.provisionPollTimer = setInterval(async () => {
    attempts++;
    if (attempts > 10) {
      clearInterval(state.provisionPollTimer);
      state.provisionPollTimer = null;
      return;
    }
    try {
      const w = await api('GET', `/devices/${deviceId}/wifi`);
      state.wifiCache[deviceId] = w;
      if (w.connected && w.ip && w.ip !== '0.0.0.0') {
        clearInterval(state.provisionPollTimer);
        state.provisionPollTimer = null;
        toast(`探针已连上 Wi-Fi，获得 IP：${w.ip}`, 'ok', 4800);
        await refreshStatus({ loadExtras: true });
      }
    } catch {
      // Ignore while transitioning
    }
  }, 1500);
}

/* ==================== Interactive Modals ==================== */
function openAddByIpModal() {
  closePopover();
  openModal({
    eyebrow: 'DISCOVER BY IP',
    title: '按局域网 IPv4 地址添加设备',
    kind: 'add-ip',
    bodyHtml: `
      <div class="form-field">
        <label class="field-label" for="ipInput">设备局域网 IPv4 地址</label>
        <input type="text" class="input mono" id="ipInput" placeholder="例如：192.168.137.103" autocomplete="off" />
        <span class="field-hint">仅允许 RFC1918 私有局域网或链路本地地址；用于 mDNS 被路由器隔离的环境。</span>
      </div>
      <div class="inline-note err" id="ipErr" hidden></div>
    `,
    footHtml: `
      <button type="button" class="btn light-surface" id="btnIpCancel">取消</button>
      <button type="button" class="btn btn-primary light-surface" id="btnIpSubmit">查找并添加</button>
    `,
  });
  const input = $('ipInput');
  input?.focus();
  $('btnIpCancel')?.addEventListener('click', () => closeModal(true));
  const submit = async () => {
    const ip = (input?.value || '').trim();
    const errBox = $('ipErr');
    if (!ip) {
      errBox.hidden = false;
      errBox.textContent = '请输入有效的局域网 IPv4 地址';
      return;
    }
    const btn = $('btnIpSubmit');
    btn.disabled = true;
    errBox.hidden = true;
    try {
      const res = await api('POST', '/discover', { ip });
      if (res.device_id) state.selectedId = res.device_id;
      await closeModal(false);
      toast(`已发现设备 ${res.device_id || ip}`, 'ok');
      await refreshStatus({ loadExtras: true });
    } catch (err) {
      errBox.hidden = false;
      errBox.textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  };
  $('btnIpSubmit')?.addEventListener('click', submit);
  input?.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
}

function openHotspotProvisionModal(dev) {
  const hs = state.hotspot;
  openModal({
    eyebrow: 'ONE-CLICK HOTSPOT',
    title: '一键配置本机 2.4 GHz 移动热点',
    kind: 'hotspot-provision',
    bodyHtml: `
      <div class="section-box" style="margin-bottom:12px;">
        <div class="kv-grid" style="margin-bottom:0;background:var(--surface);">
          <div class="kv-item"><span class="kv-label">本机热点名称</span><span class="kv-val mono">${esc(hs?.ssid || '—')}</span></div>
          <div class="kv-item"><span class="kv-label">热点频段</span><span class="kv-val mono">${esc(hs?.band || '2.4 GHz')}</span></div>
        </div>
      </div>
      <p style="font-size:13px;color:var(--text-2);line-height:1.65;">
        点击确认后，本地后端将直接通过 Windows WinRT 在内存中读取本机热点名称与密码，并直接写入设备 <strong class="mono">${esc(deviceDisplayName(dev))}</strong>。<br/>
        密码全程不回传浏览器、不写入磁盘或日志。
      </p>
      <div class="inline-note err" id="hsErr" hidden></div>
    `,
    footHtml: `
      <button type="button" class="btn light-surface" id="btnHsManual">改为手动输入</button>
      <button type="button" class="btn light-surface" id="btnHsCancel">取消</button>
      <button type="button" class="btn btn-primary light-surface" id="btnHsGo">立即一键配置</button>
    `,
  });
  $('btnHsCancel')?.addEventListener('click', () => closeModal(true));
  $('btnHsManual')?.addEventListener('click', () => {
    closeModal(false);
    const mode = (dev.connected && dev.board_link?.profiles_supported) ? 'add' : 'configure';
    openWifiFormModal(dev, { mode, ssid: hs?.ssid || '' });
  });
  $('btnHsGo')?.addEventListener('click', async () => {
    const btn = $('btnHsGo');
    const errBox = $('hsErr');
    btn.disabled = true;
    btn.innerHTML = `<span class="spin"></span><span>正在写入探针...</span>`;
    errBox.hidden = true;
    try {
      const res = await api('POST', `/devices/${dev.device_id}/wifi/hotspot`, {});
      await closeModal(false);
      toast(res.message || `已将热点「${res.ssid}」配置到探针`, 'ok', 4200);
      await refreshStatus({ loadExtras: true });
      if (!res.trial) startPostProvisionPoll(dev.device_id);
    } catch (err) {
      errBox.hidden = false;
      errBox.textContent = err.message;
      btn.disabled = false;
      btn.textContent = '立即一键配置';
    }
  });
}

function openWifiFormModal(dev, { mode = 'add', ssid = '' } = {}) {
  const isEdit = mode === 'edit';
  openModal({
    eyebrow: isEdit ? 'EDIT WI-FI' : 'ADD WI-FI',
    title: isEdit ? `修改「${ssid}」的密码` : '配置 2.4 GHz Wi-Fi 网络',
    kind: 'wifi-form',
    bodyHtml: `
      <div class="form-field">
        <label class="field-label" for="wfSsid">网络名称（SSID · 仅支持 2.4 GHz）</label>
        <input type="text" class="input mono" id="wfSsid" value="${esc(ssid)}" ${isEdit ? 'readonly' : ''} placeholder="1–32 字节 2.4 GHz Wi-Fi 名称" autocomplete="off" />
      </div>
      <div class="form-field" id="wfPassWrap">
        <label class="field-label" for="wfPass">Wi-Fi 密码（8–63 字节）</label>
        <div class="input-wrap">
          <input type="password" class="input mono" id="wfPass" placeholder="输入 WPA2/WPA3 密码" autocomplete="new-password" style="padding-right:52px;" />
          <button type="button" class="input-eye" id="wfToggleEye">显示</button>
        </div>
      </div>
      <label class="check-label">
        <input type="checkbox" id="wfOpenNet" />
        <span>无密码开放网络（Open Wi-Fi）</span>
      </label>
      <div class="inline-note err" id="wfErr" hidden></div>
    `,
    footHtml: `
      <button type="button" class="btn light-surface" id="wfCancel">取消</button>
      <button type="button" class="btn btn-primary light-surface" id="wfSubmit">${isEdit ? '更新密码' : '保存配置'}</button>
    `,
  });

  const ssidEl = $('wfSsid');
  const passEl = $('wfPass');
  const openEl = $('wfOpenNet');
  const eyeEl = $('wfToggleEye');
  const errEl = $('wfErr');

  (isEdit ? passEl : ssidEl)?.focus();

  eyeEl?.addEventListener('click', () => {
    const show = passEl.type === 'password';
    passEl.type = show ? 'text' : 'password';
    eyeEl.textContent = show ? '隐藏' : '显示';
  });

  openEl?.addEventListener('change', () => {
    passEl.disabled = openEl.checked;
    if (openEl.checked) passEl.value = '';
  });

  $('wfCancel')?.addEventListener('click', () => closeModal(true));

  const submit = async () => {
    const targetSsid = ssidEl.value;
    const password = openEl.checked ? '' : passEl.value;
    const sLen = utf8Bytes(targetSsid);
    const pLen = utf8Bytes(password);
    if (sLen < 1 || sLen > 32) {
      errEl.hidden = false;
      errEl.textContent = '网络名称需为 1–32 字节（UTF-8）';
      return;
    }
    if (!openEl.checked && (pLen < 8 || pLen > 63)) {
      errEl.hidden = false;
      errEl.textContent = 'Wi-Fi 密码需为 8–63 字节；若无密码请勾选「无密码开放网络」';
      return;
    }
    const btn = $('wfSubmit');
    btn.disabled = true;
    errEl.hidden = true;
    try {
      let res;
      if (mode === 'add' || mode === 'edit') {
        res = await api('POST', `/devices/${dev.device_id}/wifi/profiles`, {
          action: mode,
          ssid: targetSsid,
          password,
        });
      } else {
        res = await api('POST', `/devices/${dev.device_id}/wifi`, { ssid: targetSsid, password });
      }
      await closeModal(false);
      toast(res.message || 'Wi-Fi 配置已保存', 'ok', 4200);
      await refreshStatus({ loadExtras: true });
      if (!res.trial && mode === 'configure') startPostProvisionPoll(dev.device_id);
    } catch (err) {
      errEl.hidden = false;
      errEl.textContent = err.message;
      btn.disabled = false;
    }
  };
  $('wfSubmit')?.addEventListener('click', submit);
  passEl?.addEventListener('keydown', (e) => { if (e.key === 'Enter') submit(); });
}

function openPairingModal(dev, pairReq) {
  const rid = pairReq.request_id;
  const colors = pairReq.colors || [];
  const totalSec = pairReq.timeout || 60;
  const startedAt = Date.now();
  let activeLed = 0;

  const chipsHtml = colors.map((ch, idx) => {
    const info = COLOR_MAP[ch] || { cls: 'c-blue', label: ch };
    return `
      <div class="led-chip" data-led-idx="${idx}">
        <span class="led-orb ${info.cls}"></span>
        <span class="led-label">${esc(info.label)}</span>
        <span class="led-idx mono">#${idx + 1}</span>
      </div>
    `;
  }).join('');

  let finished = false;
  const cancelPair = async () => {
    if (finished) return;
    finished = true;
    try {
      await api('DELETE', `/pair/${rid}`);
    } catch {
      // Ignore already expired
    }
  };

  openModal({
    eyebrow: 'SECURE PAIRING · 10-COLOR LED',
    title: `安全配对 · ${deviceDisplayName(dev)}`,
    kind: 'pairing',
    bodyHtml: `
      <p style="font-size:13px;color:var(--text-2);line-height:1.6;">
        请核对探针 RGB 指示灯闪烁的 <strong>10 色顺序</strong> 与下方完全一致后，<strong>短按</strong>设备按键确认；若不一致请长按拒绝。
      </p>
      <div class="led-grid" id="pairLedGrid">${chipsHtml}</div>
      <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--text-muted);margin-bottom:6px;">
        <span id="pairStatusText">等待设备按键确认...</span>
        <span class="mono" id="pairCountdown">${totalSec}s</span>
      </div>
      <div class="progress-track"><div class="progress-fill" id="pairProgressFill" style="width:100%;"></div></div>
    `,
    footHtml: `<button type="button" class="btn btn-danger" id="btnCancelPair">取消配对</button>`,
    onClose: cancelPair,
  });

  $('btnCancelPair')?.addEventListener('click', async () => {
    await cancelPair();
    await closeModal(false);
    toast('已取消配对请求', 'info');
  });

  state.pairLedTimer = setInterval(() => {
    const chips = dom.modalBody.querySelectorAll('.led-chip');
    chips.forEach((c, i) => c.classList.toggle('active', i === activeLed));
    activeLed = (activeLed + 1) % Math.max(1, chips.length);
  }, 550);

  state.pairPollTimer = setInterval(async () => {
    const elapsed = (Date.now() - startedAt) / 1000;
    const rem = Math.max(0, totalSec - elapsed);
    const cd = $('pairCountdown');
    const bar = $('pairProgressFill');
    if (cd) cd.textContent = `${Math.ceil(rem)}s`;
    if (bar) bar.style.width = `${Math.max(0, (rem / totalSec) * 100)}%`;

    try {
      const r = await api('GET', `/pair/${rid}`);
      if (r.state === 'paired') {
        finished = true;
        await closeModal(false);
        toast(`已完成与「${deviceDisplayName(dev)}」的安全配对`, 'ok', 4000);
        await refreshStatus({ loadExtras: true });
      } else if (r.state !== 'waiting') {
        finished = true;
        await closeModal(false);
        toast(r.error || '配对已取消或超时', 'warn', 4000);
        await refreshStatus();
      }
    } catch (err) {
      finished = true;
      await closeModal(false);
      toast(err.message, 'err');
    }
  }, 500);
}

/* ==================== Firmware & Software Update Modal ==================== */
async function inspectEsp32S3AppBin(buffer) {
  const data = new Uint8Array(buffer);
  const view = new DataView(buffer);
  const MAX_IMAGE = 3 * 1024 * 1024;
  if (data.length < 352 || data.length > MAX_IMAGE || data[0] !== 0xe9 || data[1] < 1 || data[1] > 16) {
    throw new Error('请选择完整的 RMLink ESP32-S3 应用 .bin，不支持合并镜像或引导程序');
  }
  if (view.getUint16(12, true) !== 9) {
    throw new Error('固件目标芯片不是 ESP32-S3');
  }
  let pos = 24;
  let checksum = 0xef;
  for (let i = 0; i < data[1]; i++) {
    if (pos + 8 > data.length) throw new Error('固件段头被截断');
    const segSize = view.getUint32(pos + 4, true);
    pos += 8;
    if (pos + segSize > data.length || (i === 0 && segSize < 320)) {
      throw new Error('固件段长度无效');
    }
    for (let j = pos; j < pos + segSize; j++) checksum ^= data[j];
    pos += segSize;
  }
  const checksumAt = Math.floor((pos + 16) / 16) * 16 - 1;
  if (checksumAt >= data.length || data[checksumAt] !== checksum) {
    throw new Error('ESP32 固件校验和不匹配');
  }
  let end = checksumAt + 1;
  if (data[23] === 1) {
    const expectedHash = new Uint8Array(await crypto.subtle.digest('SHA-256', data.slice(0, end)));
    const actualHash = data.slice(end, end + 32);
    if (actualHash.length !== 32 || bytesToHex(expectedHash) !== bytesToHex(actualHash)) {
      throw new Error('ESP32 镜像内部 SHA256 不匹配，文件可能已损坏');
    }
    end += 32;
  } else if (data[23] !== 0) {
    throw new Error('镜像摘要标志无效');
  }
  if (end !== data.length) {
    throw new Error('应用镜像包含未知尾部数据；请导入未合并的 RMLink 应用镜像');
  }
  if (view.getUint32(32, true) !== 0xabcd5432) {
    throw new Error('该应用镜像缺少 ESP-IDF App Descriptor');
  }
  const dec = new TextDecoder('ascii');
  const projRaw = data.slice(80, 112);
  const projNull = projRaw.indexOf(0);
  const projName = dec.decode(projNull >= 0 ? projRaw.slice(0, projNull) : projRaw);
  if (projName !== 'rmlink') {
    throw new Error('该应用镜像不属于 RMLink 项目');
  }
  const verRaw = data.slice(48, 80);
  const verNull = verRaw.indexOf(0);
  const version = dec.decode(verNull >= 0 ? verRaw.slice(0, verNull) : verRaw);
  if (!/^\d+\.\d+\.\d+$/.test(version)) {
    throw new Error('固件版本号格式无效');
  }
  const meta = data.slice(288, 352);
  if (dec.decode(meta.slice(0, 8)) !== 'RMLKOTA1') {
    throw new Error('此固件缺少 RMLink OTA 配置描述（需 0.3.0 及以上构建）');
  }
  const fullSha = bytesToHex(new Uint8Array(await crypto.subtle.digest('SHA-256', data)));
  const profileSha = bytesToHex(new Uint8Array(await crypto.subtle.digest('SHA-256', meta))).slice(0, 16);
  const elfSha = bytesToHex(data.slice(176, 208));
  return {
    bytes: data.length,
    version,
    sha256: fullSha,
    profile: profileSha,
    elf_sha256: elfSha,
    chip: 'ESP32-S3',
    raw: data,
  };
}

async function openUpdateModal() {
  const dev = currentDevice();
  const repo = state.status?.preferences?.firmware_repository || state.status?.default_repository || 'zhuangyan114/RMLink';

  openModal({
    eyebrow: 'FIRMWARE & SOFTWARE',
    title: '固件 OTA 与客户端更新',
    wide: true,
    kind: 'update',
    bodyHtml: `
      <div class="stack">
        <!-- Probe Firmware OTA -->
        <div class="section-box">
          <div class="section-head">
            <div>
              <div class="section-title">探针固件 OTA（${esc(dev ? deviceDisplayName(dev) : '未连接设备')}）</div>
              <div class="section-sub">写入备用分区校验后重启，新固件异常时自动回滚至旧版本</div>
            </div>
            <span class="status-badge" id="fwSupportBadge">读取中...</span>
          </div>

          <div class="kv-grid" style="background:var(--surface);" id="fwInfoGrid">
            <div class="kv-item"><span class="kv-label">当前固件版本</span><span class="kv-val mono" id="fwCurVer">${esc(dev?.firmware ? 'v' + dev.firmware : '—')}</span></div>
            <div class="kv-item"><span class="kv-label">硬件配置指纹</span><span class="kv-val mono" id="fwProfile">—</span></div>
            <div class="kv-item"><span class="kv-label">OTA 槽位与回滚</span><span class="kv-val mono" id="fwSlot">—</span></div>
            <div class="kv-item"><span class="kv-label">备用分区容量</span><span class="kv-val mono" id="fwMaxBytes">—</span></div>
          </div>

          <div class="form-row" style="margin-bottom:10px;flex-wrap:wrap;">
            <input type="text" class="input mono" id="fwRepoInput" value="${esc(repo)}" style="flex:1;min-width:180px;" placeholder="owner/repo" />
            <label class="check-label" style="white-space:nowrap;">
              <input type="checkbox" id="fwPrerelease" />
              <span>含测试版</span>
            </label>
            <button type="button" class="btn btn-sm light-surface" id="btnCheckFwLatest">检查最新固件</button>
          </div>

          <div id="fwLatestBox" hidden class="inline-note accent" style="margin-top:0;margin-bottom:10px;"></div>
          <div id="fwProgressBox" hidden style="margin-bottom:10px;">
            <div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:5px;">
              <span id="fwProgressText">准备中...</span>
              <span class="mono" id="fwProgressPct">0%</span>
            </div>
            <div class="progress-track"><div class="progress-fill" id="fwProgressFill"></div></div>
            <div style="display:flex;justify-content:flex-end;margin-top:8px;">
              <button type="button" class="btn btn-xs btn-danger" id="btnCancelOta">取消升级</button>
            </div>
          </div>

          <div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);">
            <div class="section-title" style="font-size:12.5px;margin-bottom:8px;">本地应用固件 .bin 离线校验与刷写</div>
            <div class="drop-zone" id="binDropZone">
              <input type="file" id="binFileInput" accept=".bin" hidden />
              <div style="font-weight:500;margin-bottom:3px;">点击选择或拖入 RMLink 应用固件（.bin）</div>
              <div class="muted" style="font-size:11.5px;">在浏览器内离线校验 ESP32-S3 镜像头、RMLKOTA1 硬件配置与 SHA-256</div>
            </div>
            <div id="binInspectBox" hidden style="margin-top:10px;"></div>
          </div>
        </div>

        <!-- Host Client Update -->
        <div class="section-box">
          <div class="section-head">
            <div>
              <div class="section-title">RMLink 控制台与客户端软件</div>
              <div class="section-sub mono">当前版本：v${esc(state.status?.version || '—')}</div>
            </div>
            <button type="button" class="btn btn-sm light-surface" id="btnCheckClientUpdate">检查软件更新</button>
          </div>
          <div id="clientUpdateBox" class="muted" style="font-size:12px;">点击右上角按钮从 GitHub Release 检查最新 Windows 安装包与 SHA-256 校验信息。</div>
        </div>
      </div>
    `,
    footHtml: `<button type="button" class="btn light-surface" id="btnUpdClose">关闭</button>`,
  });

  $('btnUpdClose')?.addEventListener('click', () => closeModal(true));

  let fwInfo = null;
  if (dev && dev.connected) {
    try {
      fwInfo = await api('GET', `/devices/${dev.device_id}/firmware`);
      state.firmwareCache[dev.device_id] = fwInfo;
      $('fwCurVer').textContent = fwInfo.version ? `v${fwInfo.version}` : '—';
      $('fwProfile').textContent = fwInfo.profile || '—';
      const slotName = fwInfo.slot === 16 ? 'OTA_0' : fwInfo.slot === 17 ? 'OTA_1' : `槽位 ${fwInfo.slot ?? '—'}`;
      $('fwSlot').textContent = fwInfo.supported ? `${slotName} · ${fwInfo.rollback ? '支持回滚' : '无回滚'}` : '未迁移 OTA';
      $('fwMaxBytes').textContent = fwInfo.max_bytes ? fmtBytes(fwInfo.max_bytes) : '—';
      const badge = $('fwSupportBadge');
      badge.className = `status-badge ${fwInfo.supported ? 'ok' : 'warn'}`;
      badge.textContent = fwInfo.supported ? '支持 USB / Wi-Fi OTA' : '不支持 OTA';
    } catch (err) {
      $('fwSupportBadge').textContent = '读取失败';
      toast(err.message, 'err');
    }
  } else {
    $('fwSupportBadge').textContent = '设备未连接';
  }

  // GitHub firmware latest check
  $('btnCheckFwLatest')?.addEventListener('click', async () => {
    const btn = $('btnCheckFwLatest');
    const box = $('fwLatestBox');
    const targetRepo = ($('fwRepoInput')?.value || '').trim();
    const pre = Boolean($('fwPrerelease')?.checked);
    btn.disabled = true;
    box.hidden = false;
    box.className = 'inline-note accent';
    box.textContent = '正在查询 GitHub Release...';
    try {
      const rel = await api('GET', `/firmware/latest?repo=${encodeURIComponent(targetRepo)}&prerelease=${pre ? '1' : '0'}`);
      state.latestFwRelease = rel;
      renderTopbar();
      const matched = fwInfo?.supported
        ? rel.images?.find((im) => im.profile === fwInfo.profile || im.profile === fwInfo.migration_profile)
        : null;
      const sameVer = fwInfo?.version && fwInfo.version === rel.version;
      box.innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <div>
            <strong>最新版本：v${esc(rel.version)}</strong>${rel.prerelease ? ' <span class="tag-pill warn">测试版</span>' : ''}
            <div class="muted" style="font-size:11.5px;margin-top:2px;">
              ${!fwInfo?.supported
                ? '当前无支持 OTA 的在线设备'
                : matched
                  ? (sameVer ? `当前设备已是最新版本 v${esc(rel.version)}` : `匹配当前硬件配置（${esc(matched.file)} · ${fmtBytes(matched.size)}）`)
                  : '该 Release 未包含与当前设备硬件配置指纹一致的镜像'}
            </div>
          </div>
          ${dev?.connected && fwInfo?.supported && matched
            ? `<button type="button" class="btn btn-sm btn-primary light-surface" id="btnStartGithubOta">${sameVer ? '重新刷写' : '在线一键升级'}</button>`
            : ''}
        </div>
      `;
      $('btnStartGithubOta')?.addEventListener('click', async () => {
        const ok = await confirmDialog({
          eyebrow: 'CONFIRM OTA',
          title: `升级设备固件至 v${rel.version}？`,
          message: `将从 ${rel.repository} 下载并验证 SHA-256，写入备用分区并自动重启设备。升级期间请勿断开电源。`,
          confirmLabel: '开始升级',
        });
        if (!ok) return;
        await openUpdateModal();
        try {
          await api('POST', `/devices/${dev.device_id}/firmware/update-latest`, {
            repository: targetRepo,
            prerelease: pre,
          });
          startGithubOtaPoll(dev.device_id);
        } catch (err) {
          toast(err.message, 'err');
        }
      });
    } catch (err) {
      box.className = 'inline-note err';
      box.textContent = err.message;
    } finally {
      btn.disabled = false;
    }
  });

  // Check if an OTA job is already running
  if (dev) {
    const existingJob = state.status?.ota_jobs?.[dev.device_id];
    if (existingJob && !existingJob.done) {
      startGithubOtaPoll(dev.device_id);
    }
  }

  // Local .bin picker & drag-drop
  const dropZone = $('binDropZone');
  const fileInput = $('binFileInput');
  const inspectBox = $('binInspectBox');

  const handleBinFile = async (file) => {
    if (!file) return;
    inspectBox.hidden = false;
    inspectBox.innerHTML = `<div class="inline-note">正在校验 ${esc(file.name)}...</div>`;
    try {
      const buf = await file.arrayBuffer();
      const parsed = await inspectEsp32S3AppBin(buf);
      const profileMatches = fwInfo?.supported && (parsed.profile === fwInfo.profile || parsed.profile === fwInfo.migration_profile);
      inspectBox.innerHTML = `
        <div class="inline-note ${!fwInfo?.supported ? 'warn' : profileMatches ? 'ok' : 'err'}" style="margin-top:0;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <div>
              <strong>${esc(file.name)}</strong> · <span class="mono">v${esc(parsed.version)}</span> · ${fmtBytes(parsed.bytes)}
              <div style="font-size:11.5px;margin-top:2px;">配置指纹 <span class="mono">${esc(parsed.profile)}</span> · SHA256 <span class="mono">${esc(parsed.sha256.slice(0, 16))}…</span></div>
              <div style="font-size:11.5px;margin-top:2px;">${!dev?.connected ? '请先连接设备后再刷写' : !fwInfo?.supported ? '当前设备不支持 OTA' : profileMatches ? '硬件配置指纹完全匹配，可以安全刷写' : `硬件配置指纹不匹配（设备为 ${esc(fwInfo.profile)}），已禁止刷写`}</div>
            </div>
            ${dev?.connected && profileMatches
              ? `<button type="button" class="btn btn-sm btn-primary light-surface" id="btnFlashLocalBin">开始刷写此固件</button>`
              : ''}
          </div>
        </div>
      `;
      $('btnFlashLocalBin')?.addEventListener('click', () => runLocalBinUpload(dev.device_id, parsed));
    } catch (err) {
      inspectBox.innerHTML = `<div class="inline-note err" style="margin-top:0;">校验失败：${esc(err.message)}</div>`;
    }
  };

  dropZone?.addEventListener('click', () => fileInput?.click());
  fileInput?.addEventListener('change', () => handleBinFile(fileInput.files?.[0]));
  dropZone?.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('dragover'); });
  dropZone?.addEventListener('dragleave', () => dropZone.classList.remove('dragover'));
  dropZone?.addEventListener('drop', (e) => {
    e.preventDefault();
    dropZone.classList.remove('dragover');
    handleBinFile(e.dataTransfer?.files?.[0]);
  });

  // Host Client Update check
  $('btnCheckClientUpdate')?.addEventListener('click', async () => {
    const btn = $('btnCheckClientUpdate');
    const box = $('clientUpdateBox');
    btn.disabled = true;
    box.innerHTML = '正在检查 GitHub 最新控制台安装包...';
    try {
      const rel = await api('GET', `/client/update?repo=${encodeURIComponent(($('fwRepoInput')?.value || repo).trim())}`);
      state.latestClientRelease = rel;
      renderTopbar();
      box.innerHTML = `
        <div class="inline-note ${rel.update_available ? 'accent' : 'ok'}" style="margin-top:0;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <div>
              <strong>${rel.update_available ? `发现新版本 v${esc(rel.version)}` : `当前已是最新客户端 v${esc(rel.current_version)}`}</strong>
              <div style="font-size:11.5px;margin-top:2px;">安装包：${esc(rel.file)} · ${rel.signed ? '已签名' : '未签名预览包'}</div>
            </div>
            ${rel.update_available ? `<button type="button" class="btn btn-sm btn-primary light-surface" id="btnInstallClient">下载并启动安装向导</button>` : ''}
          </div>
        </div>
      `;
      $('btnInstallClient')?.addEventListener('click', async () => {
        const b = $('btnInstallClient');
        b.disabled = true;
        b.textContent = '正在下载并校验...';
        try {
          const r = await api('POST', '/client/update/install', { repository: rel.repository });
          toast(r.message || '安装向导已启动', 'ok', 5000);
        } catch (err) {
          toast(err.message, 'err');
          b.disabled = false;
          b.textContent = '下载并启动安装向导';
        }
      });
    } catch (err) {
      box.innerHTML = `<div class="inline-note err" style="margin-top:0;">${esc(err.message)}</div>`;
    } finally {
      btn.disabled = false;
    }
  });
}

function startGithubOtaPoll(deviceId) {
  const progBox = $('fwProgressBox');
  const progText = $('fwProgressText');
  const progPct = $('fwProgressPct');
  const progFill = $('fwProgressFill');
  if (!progBox) return;
  progBox.hidden = false;

  $('btnCancelOta')?.addEventListener('click', async () => {
    try {
      await api('DELETE', `/devices/${deviceId}/firmware/job`);
      toast('已取消固件升级', 'info');
    } catch (err) {
      toast(err.message, 'err');
    }
  });

  if (state.otaPollTimer) clearInterval(state.otaPollTimer);
  state.otaPollTimer = setInterval(async () => {
    try {
      const job = await api('GET', `/devices/${deviceId}/firmware/job`);
      const pct = job.bytes > 0 ? Math.min(100, Math.round((job.received / job.bytes) * 100)) : (job.done ? 100 : 8);
      if (progText) progText.textContent = job.message || job.phase;
      if (progPct) progPct.textContent = `${pct}%`;
      if (progFill) {
        progFill.style.width = `${pct}%`;
        progFill.className = `progress-fill ${job.phase === 'boot_confirmed' ? 'ok' : ''}`;
      }
      if (job.done) {
        clearInterval(state.otaPollTimer);
        state.otaPollTimer = null;
        toast(job.message || '固件升级流程结束', job.phase === 'boot_confirmed' ? 'ok' : job.phase === 'failed' ? 'err' : 'warn', 5000);
        await refreshStatus({ loadExtras: true });
      }
    } catch {
      // Ignore transient poll errors while rebooting
    }
  }, 600);
}

async function runLocalBinUpload(deviceId, parsed) {
  const progBox = $('fwProgressBox');
  const progText = $('fwProgressText');
  const progPct = $('fwProgressPct');
  const progFill = $('fwProgressFill');
  let aborted = false;
  let uploadId = null;
  if (progBox) progBox.hidden = false;
  if (progText) progText.textContent = `正在初始化 OTA 写入 v${parsed.version}...`;
  if (progFill) { progFill.style.width = '2%'; progFill.className = 'progress-fill'; }

  const cancelBtn = $('btnCancelOta');
  const onCancel = async () => {
    aborted = true;
    if (uploadId) {
      try { await api('POST', `/devices/${deviceId}/firmware`, { action: 'abort', upload_id: uploadId }); } catch {}
    }
  };
  cancelBtn?.addEventListener('click', onCancel, { once: true });

  try {
    const begun = await api('POST', `/devices/${deviceId}/firmware`, {
      action: 'begin',
      size: parsed.bytes,
      sha256: parsed.sha256,
      profile: parsed.profile,
      elf_sha256: parsed.elf_sha256,
    });
    uploadId = begun.upload_id;
    for (let offset = 0; offset < parsed.raw.length; offset += 4096) {
      if (aborted) throw new Error('已取消本地固件刷写，原启动分区未受影响');
      const chunk = parsed.raw.subarray(offset, offset + 4096);
      const res = await api('POST', `/devices/${deviceId}/firmware`, {
        action: 'write',
        upload_id: uploadId,
        offset,
        data: bytesToBase64(chunk),
      });
      const pct = Math.min(100, Math.round((res.received / parsed.bytes) * 100));
      if (progText) progText.textContent = `正在写入备用分区 (${fmtBytes(res.received)} / ${fmtBytes(parsed.bytes)})...`;
      if (progPct) progPct.textContent = `${pct}%`;
      if (progFill) progFill.style.width = `${pct}%`;
    }
    if (progText) progText.textContent = '写入完成，正在校验并重启设备...';
    await api('POST', `/devices/${deviceId}/firmware`, { action: 'finish', upload_id: uploadId });
    uploadId = null;
    if (progFill) progFill.className = 'progress-fill ok';
    toast(`固件 v${parsed.version} 已写入并触发重启，请等待探针上线确认`, 'ok', 5000);
    await refreshStatus({ loadExtras: true });
  } catch (err) {
    toast(err.message, 'err', 4500);
    if (progText) progText.textContent = err.message;
  }
}

/* ==================== Service & Diagnostics Modal ==================== */
async function openServiceModal() {
  openModal({
    eyebrow: 'LOCAL SERVICE & DIAGNOSTICS',
    title: '后台服务、自检与日志',
    wide: true,
    kind: 'service',
    bodyHtml: `
      <div class="stack">
        <div class="section-box">
          <div class="section-head" style="margin-bottom:10px;">
            <div>
              <div class="section-title">每用户本地后台服务（RMLinkConnector）</div>
              <div class="section-sub mono">版本 v${esc(state.status?.version || '—')} · 监听 127.0.0.1:${esc(state.status?.api_port || 3243)}</div>
            </div>
            <div class="row-actions">
              <button type="button" class="btn btn-sm light-surface" id="btnExportDiag">导出脱敏报告</button>
              <button type="button" class="btn btn-sm btn-danger" id="btnRestartService">安全重启服务</button>
            </div>
          </div>

          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding-top:10px;border-top:1px solid var(--border);">
            <div>
              <div style="font-size:13px;font-weight:500;">登录 Windows 时自动启动后台服务</div>
              <div class="muted" style="font-size:11.5px;" id="autostartHint">开机后自动发现已配对探针，Orbit 可随时直连</div>
            </div>
            <button type="button" class="spring-toggle" id="autostartToggle" role="switch" aria-checked="false" disabled>
              <span class="spring-toggle-thumb"></span>
            </button>
          </div>
        </div>

        <div class="section-box">
          <div class="section-head">
            <div class="section-title">健康自检清单</div>
            <button type="button" class="btn btn-xs light-surface" id="btnReloadDiag">刷新自检</button>
          </div>
          <div class="row-list" id="diagChecksList">
            <div class="muted" style="font-size:12px;">正在运行自检...</div>
          </div>
        </div>

        <div class="section-box">
          <div class="section-head">
            <div class="section-title">近期服务日志</div>
            <div class="row-actions">
              <button type="button" class="btn btn-xs light-surface" id="btnLogStd">service.log</button>
              <button type="button" class="btn btn-xs light-surface" id="btnLogErr">service-error.log</button>
              <button type="button" class="btn btn-xs light-surface" id="btnCopyLog">复制</button>
            </div>
          </div>
          <div class="log-box" id="serviceLogBox">正在加载日志...</div>
        </div>
      </div>
    `,
    footHtml: `<button type="button" class="btn light-surface" id="btnSvcClose">关闭</button>`,
  });

  $('btnSvcClose')?.addEventListener('click', () => closeModal(true));

  let lastDiag = null;
  let logsData = { files: {} };
  let activeLogFile = 'service.log';

  const loadDiag = async () => {
    try {
      lastDiag = await api('GET', '/diagnostics');
      const wrap = $('diagChecksList');
      if (!wrap) return;
      wrap.innerHTML = (lastDiag.checks || []).map((c) => `
        <div class="list-row diag-row">
          <div class="list-row-left">
            <span class="dot ${c.ok ? 'ok' : 'warn'}"></span>
            <span class="row-name truncate">${esc(c.name)}</span>
          </div>
          <span class="diag-detail mono">${esc(friendlyError(c.detail))}</span>
        </div>
      `).join('');
    } catch (err) {
      toast(err.message, 'err');
    }
  };

  const renderLog = () => {
    const box = $('serviceLogBox');
    if (!box) return;
    box.textContent = logsData.files?.[activeLogFile] || '暂无日志记录';
    box.scrollTop = box.scrollHeight;
  };

  const loadLogs = async () => {
    try {
      logsData = await api('GET', '/logs?lines=120');
      renderLog();
    } catch (err) {
      if ($('serviceLogBox')) $('serviceLogBox').textContent = err.message;
    }
  };

  const loadAutostart = async () => {
    const toggle = $('autostartToggle');
    const hint = $('autostartHint');
    if (!toggle) return;
    try {
      const info = await api('GET', '/autostart');
      setToggleProgress(toggle, Boolean(info.start_at_logon), false);
      toggle.disabled = !info.supported;
      if (info.message && hint) hint.textContent = info.message;
    } catch (err) {
      toggle.disabled = true;
      if (hint) hint.textContent = err.message;
    }
  };

  $('autostartToggle')?.addEventListener('click', async () => {
    const toggle = $('autostartToggle');
    const next = toggle.getAttribute('aria-checked') !== 'true';
    setToggleProgress(toggle, next, true);
    toggle.disabled = true;
    try {
      await api('POST', '/autostart', { enabled: next });
      toast(next ? '已开启登录自动启动' : '已关闭登录自动启动', 'ok');
    } catch (err) {
      setToggleProgress(toggle, !next, true);
      toast(err.message, 'err');
    } finally {
      toggle.disabled = false;
    }
  });

  $('btnReloadDiag')?.addEventListener('click', () => { loadDiag(); loadLogs(); });
  $('btnLogStd')?.addEventListener('click', () => { activeLogFile = 'service.log'; renderLog(); });
  $('btnLogErr')?.addEventListener('click', () => { activeLogFile = 'service-error.log'; renderLog(); });
  $('btnCopyLog')?.addEventListener('click', () => copyText($('serviceLogBox')?.textContent || '', '已复制日志内容'));

  $('btnExportDiag')?.addEventListener('click', () => {
    if (!lastDiag) return;
    const blob = new Blob([JSON.stringify(lastDiag, null, 2) + '\n'], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `rmlink-diagnostics-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.json`;
    a.click();
    URL.revokeObjectURL(url);
    toast('已导出脱敏诊断报告（不含任何凭据或密码）', 'ok');
  });

  $('btnRestartService')?.addEventListener('click', async () => {
    const ok = await confirmDialog({
      eyebrow: 'RESTART SERVICE',
      title: '安全重启 RMLink 后台服务？',
      message: '后台服务将安全重启并重新初始化本地会话。重启完成后请重新运行 rmlink web 打开控制台。若当前存在活动调试会话，操作将被拒绝。',
      confirmLabel: '确认重启',
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api('POST', '/service/restart', {});
      toast(res.message || '后台服务正在重启...', 'warn', 6000);
    } catch (err) {
      toast(err.message, 'err');
    }
  });

  await Promise.all([loadDiag(), loadLogs(), loadAutostart()]);
}

/* ==================== Popover & Global Events ==================== */
function setPopoverManageMode(active) {
  state.popoverManageMode = Boolean(active);
  state.popoverSelected.clear();
  renderTopbar();
}

function openBatchRemoveConfirm() {
  const devices = sortedDevices();
  const defaultId = state.status?.preferences?.default_device || null;
  const targets = devices.filter((d) => state.popoverSelected.has(d.device_id) && deviceRemovalMeta(d).removable);
  if (!targets.length) return;

  const hasConnected = targets.some((d) => d.connected);
  const hasDefault = targets.some((d) => d.device_id === defaultId);
  const warns = [];
  if (hasConnected) warns.push('所选设备中包含当前已连接设备，移除前将自动断开连接');
  if (hasDefault) warns.push('包含默认设备，移除后将取消默认设备设置');

  openModal({
    eyebrow: 'BATCH REMOVE',
    title: `移除所选的 ${targets.length} 台设备？`,
    kind: 'batch-remove',
    bodyHtml: `
      <p style="font-size:13px;color:var(--text-2);line-height:1.65;">
        仅从本机清除配对记录、别名缓存与本地凭据，不会清除探针板端保存的其他电脑授权。离线旧设备将直接从列表消失；仍在 USB 或局域网在线的设备会变为“未配对”。
      </p>
      ${warns.length ? `<div class="inline-note warn" style="margin-top:10px;">${esc(warns.join('；'))}。</div>` : ''}
      <div class="batch-confirm-list">
        ${targets.map((d) => {
          const st = deviceStatusInfo(d);
          const isDef = d.device_id === defaultId;
          const tag = d.active_transport ? d.active_transport.toUpperCase() : st.label;
          return `
            <div class="batch-confirm-row">
              <div class="batch-confirm-main">
                <span class="dot ${st.tone}"></span>
                <div class="batch-confirm-meta">
                  <div class="batch-confirm-name">
                    <span class="truncate">${esc(deviceDisplayName(d))}</span>
                    ${isDef ? '<span class="tag-pill accent">默认</span>' : ''}
                  </div>
                  <div class="batch-confirm-id mono truncate">${esc(d.device_id)} · v${esc(d.firmware || '?')}</div>
                </div>
              </div>
              <span class="pop-item-tag ${st.tone === 'ok' ? 'ok' : st.tone === 'warn' ? 'warn' : ''}">${esc(tag)}</span>
            </div>
          `;
        }).join('')}
      </div>
    `,
    footHtml: `
      <button type="button" class="btn light-surface" id="btnBatchCancel">取消</button>
      <button type="button" class="btn btn-danger light-surface" id="btnBatchConfirm">确认移除 (${targets.length})</button>
    `,
  });

  $('btnBatchCancel')?.addEventListener('click', () => closeModal(false));
  $('btnBatchConfirm')?.addEventListener('click', async () => {
    const confirmBtn = $('btnBatchConfirm');
    const cancelBtn = $('btnBatchCancel');
    if (confirmBtn) {
      confirmBtn.disabled = true;
      confirmBtn.textContent = '正在移除...';
    }
    if (cancelBtn) cancelBtn.disabled = true;
    state.busyAction = true;
    try {
      const ids = targets.map((d) => d.device_id);
      const res = await api('POST', '/devices/batch-unpair', { device_ids: ids });
      const removed = res.removed || [];
      const failed = res.failed || [];
      for (const id of removed) {
        delete state.wifiCache[id];
        delete state.profilesCache[id];
        delete state.peersCache[id];
        delete state.healthCache[id];
        delete state.firmwareCache[id];
      }
      const prevSelected = state.selectedId;
      if (res.status) {
        state.status = res.status;
        state.backendLost = false;
      }
      state.popoverManageMode = false;
      state.popoverSelected.clear();
      await closeModal(false);

      const nextDev = currentDevice();
      if (!nextDev || nextDev.device_id !== prevSelected || removed.includes(prevSelected)) {
        state.history = [];
        state.metrics = null;
        state.idleRssi = null;
        state.panelRenderKey = '';
      }
      renderTopbar();
      renderGlobalAlert();
      renderLeftRail();
      renderRightPanel(false);
      if (nextDev && nextDev.device_id !== prevSelected) {
        loadTabExtras(nextDev, state.activeTab);
      }

      if (removed.length && !failed.length) {
        toast(`已从本机移除 ${removed.length} 台设备`, 'ok');
      } else if (removed.length && failed.length) {
        toast(`已移除 ${removed.length} 台，${failed.length} 台失败：${failed[0].error}`, 'warn', 5200);
      } else if (failed.length) {
        toast(`移除失败：${failed[0].error}`, 'err', 4800);
      }
    } catch (err) {
      toast(err.message, 'err');
      if (confirmBtn) {
        confirmBtn.disabled = false;
        confirmBtn.textContent = `确认移除 (${targets.length})`;
      }
      if (cancelBtn) cancelBtn.disabled = false;
    } finally {
      state.busyAction = false;
      renderTopbar();
    }
  });
}

function openPopover() {
  state.popoverOpen = true;
  dom.deviceSwitcher.classList.add('open');
  dom.devicePopover.classList.add('open');
  dom.deviceSwitcherBtn.setAttribute('aria-expanded', 'true');
  dom.devicePopover.setAttribute('aria-hidden', 'false');
  renderTopbar();
}

function closePopover() {
  if (!state.popoverOpen) return;
  state.popoverOpen = false;
  if (state.popoverManageMode) {
    state.popoverManageMode = false;
    state.popoverSelected.clear();
  }
  dom.deviceSwitcher.classList.remove('open');
  dom.devicePopover.classList.remove('open');
  dom.deviceSwitcherBtn.setAttribute('aria-expanded', 'false');
  dom.devicePopover.setAttribute('aria-hidden', 'true');
  renderTopbar();
}

dom.deviceSwitcherBtn.addEventListener('click', (e) => {
  e.stopPropagation();
  if (state.popoverOpen) closePopover();
  else openPopover();
});

dom.btnPopManage.addEventListener('click', (e) => {
  e.stopPropagation();
  setPopoverManageMode(true);
});

dom.btnPopDone.addEventListener('click', (e) => {
  e.stopPropagation();
  setPopoverManageMode(false);
});

dom.btnPopCancelManage.addEventListener('click', (e) => {
  e.stopPropagation();
  setPopoverManageMode(false);
});

dom.btnPopPickOffline.addEventListener('click', (e) => {
  e.stopPropagation();
  const offlineIds = sortedDevices()
    .filter((d) => {
      const rm = deviceRemovalMeta(d);
      return rm.removable && rm.offline;
    })
    .map((d) => d.device_id);
  const alreadyExact = offlineIds.length > 0
    && state.popoverSelected.size === offlineIds.length
    && offlineIds.every((id) => state.popoverSelected.has(id));
  state.popoverSelected = alreadyExact ? new Set() : new Set(offlineIds);
  renderTopbar();
});

dom.btnPopPickAll.addEventListener('click', (e) => {
  e.stopPropagation();
  const removableIds = sortedDevices()
    .filter((d) => deviceRemovalMeta(d).removable)
    .map((d) => d.device_id);
  const allPicked = removableIds.length > 0 && state.popoverSelected.size === removableIds.length;
  state.popoverSelected = allPicked ? new Set() : new Set(removableIds);
  renderTopbar();
});

dom.btnPopDeleteSelected.addEventListener('click', (e) => {
  e.stopPropagation();
  openBatchRemoveConfirm();
});

dom.popoverList.addEventListener('click', (e) => {
  if (state.popoverManageMode) {
    e.stopPropagation();
    const row = e.target.closest('[data-toggle-remove]');
    if (!row || row.disabled) return;
    const id = row.dataset.toggleRemove;
    if (state.popoverSelected.has(id)) state.popoverSelected.delete(id);
    else state.popoverSelected.add(id);
    renderTopbar();
    return;
  }
  const item = e.target.closest('[data-select-device]');
  if (!item) return;
  const nextId = item.dataset.selectDevice;
  closePopover();
  if (nextId !== state.selectedId) {
    state.selectedId = nextId;
    state.history = [];
    state.metrics = null;
    state.idleRssi = null;
    state.panelRenderKey = '';
    renderTopbar();
    renderGlobalAlert();
    renderLeftRail();
    renderRightPanel(false);
    const dev = currentDevice();
    if (dev) loadTabExtras(dev, state.activeTab);
  }
});

document.addEventListener('click', (e) => {
  if (state.popoverOpen && !state.activeModal && !dom.deviceSwitcher.contains(e.target)) {
    closePopover();
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (state.activeModal) closeModal(true);
    else if (state.popoverOpen && state.popoverManageMode) setPopoverManageMode(false);
    else if (state.popoverOpen) closePopover();
  }
});

dom.modalBackdrop.addEventListener('click', (e) => {
  e.stopPropagation();
  if (e.target === dom.modalBackdrop) closeModal(true);
});
dom.btnModalClose.addEventListener('click', (e) => {
  e.stopPropagation();
  closeModal(true);
});

dom.btnPopScan.addEventListener('click', () => { closePopover(); runDiscoveryScan(); });
dom.btnPopAddIp.addEventListener('click', openAddByIpModal);
dom.btnPrimaryAction.addEventListener('click', handlePrimaryAction);
dom.btnQuickScan.addEventListener('click', runDiscoveryScan);
dom.btnCopyId.addEventListener('click', () => {
  const dev = currentDevice();
  if (dev) copyText(dev.device_id, '已复制设备编号');
});
dom.btnOpenUpdate.addEventListener('click', openUpdateModal);
dom.btnFootFirmware.addEventListener('click', openUpdateModal);
dom.btnOpenService.addEventListener('click', openServiceModal);

window.addEventListener('resize', () => {
  if (state.activeTab === 'monitor') drawChart();
});

/* ==================== Bootstrap ==================== */
applyTheme(state.theme, false);
tabControl.setValue(state.activeTab, false);
attachLightSurfaces(document);

await refreshStatus({ loadExtras: true });
loadHotspot();
await pollMetrics();

setInterval(() => {
  if (!document.hidden) refreshStatus({ loadExtras: false });
}, 2500);

setInterval(() => {
  if (!document.hidden) pollMetrics();
}, 1000);
