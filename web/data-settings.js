(() => {
  'use strict';

  const $ = (selector, root = document) => root.querySelector(selector);
  const nf = new Intl.NumberFormat('zh-CN');
  const bridgeMethods = ['get_data_settings', 'preview_data_cleanup', 'clean_history', 'choose_data_directory', 'set_data_directory'];
  const skillsStorageMethods = ['choose_skills_storage_directory', 'set_skills_storage_directory'];
  const desktopBehaviorMethods = ['get_desktop_settings', 'save_desktop_settings'];
  const dialog = $('#dataSettingsDialog');
  const openButton = $('#dataSettingsButton');
  const directoryInput = $('#dataDirectoryInput');
  const skillsSection = $('#skillsLocationSection');
  const skillsDirectoryInput = $('#skillsDirectoryInput');
  const skillsRemoveOldCheckbox = $('#skillsRemoveOldCheckbox');
  const desktopSection = $('#desktopBehaviorSection');
  const minimizeToTrayCheckbox = $('#minimizeToTrayCheckbox');
  const launchAtStartupCheckbox = $('#launchAtStartupCheckbox');
  const desktopBehaviorNote = $('#desktopBehaviorNote');
  const desktopMemoryStatus = $('#desktopMemoryStatus');
  const trimMemoryButton = $('#trimMemoryButton');
  const daysInput = $('#cleanupDaysInput');
  const status = $('#dataSettingsStatus');

  const state = {
    busy: false,
    settings: null,
    skills: null,
    desktop: null,
    preview: null,
    returnFocus: null,
    cleanupDaysTouched: false
  };

  function bridge() {
    const api = window.pywebview && window.pywebview.api;
    return api && bridgeMethods.every(name => typeof api[name] === 'function') ? api : null;
  }

  function hasSkillsStorage(api = bridge()) {
    return Boolean(api && skillsStorageMethods.every(name => typeof api[name] === 'function'));
  }

  function hasDesktopBehavior(api = bridge()) {
    return Boolean(api && desktopBehaviorMethods.every(name => typeof api[name] === 'function'));
  }

  function messageOf(error, fallback) {
    return error && error.message ? String(error.message) : fallback;
  }

  function setStatus(message = '', isError = false) {
    status.textContent = message;
    status.classList.toggle('is-error', isError);
  }

  function setBusy(busy) {
    state.busy = Boolean(busy);
    dialog.querySelectorAll('button, input').forEach(control => {
      control.disabled = state.busy && !['dataSettingsCloseIcon', 'dataSettingsCloseButton'].includes(control.id);
    });
    if (!state.busy && state.desktop) {
      if (minimizeToTrayCheckbox && state.desktop.tray_supported === false) minimizeToTrayCheckbox.disabled = true;
      if (launchAtStartupCheckbox && state.desktop.autostart_supported === false) launchAtStartupCheckbox.disabled = true;
    }
  }

  function validDays({ showError = true } = {}) {
    const raw = daysInput.value.trim();
    const value = raw ? Number(raw) : NaN;
    const valid = Number.isInteger(value) && value >= 1 && value <= 36500;
    daysInput.setAttribute('aria-invalid', valid ? 'false' : 'true');
    if (!valid && showError) setStatus('请输入 1 到 36500 之间的整数天数。', true);
    return valid ? value : null;
  }

  function isAbsolutePath(value) {
    return /^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+|\/)/.test(value);
  }

  const bytesNf = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });

  function bytesLabel(value) {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes < 0) return '—';
    if (bytes < 1024) return `${nf.format(bytes)} B`;
    const units = ['KB', 'MB', 'GB', 'TB'];
    let size = bytes / 1024;
    let unit = 0;
    while (size >= 1024 && unit < units.length - 1) {
      size /= 1024;
      unit += 1;
    }
    return `${bytesNf.format(size)} ${units[unit]}`;
  }

  function currentDirectory() {
    const value = state.settings && state.settings.directory;
    return typeof value === 'string' && value.trim() ? value : '';
  }

  function currentSkillsDirectory() {
    const value = state.skills && state.skills.directory;
    return typeof value === 'string' && value.trim() ? value : '';
  }

  function applySkillsSettings(skills) {
    if (!skillsSection || !skills || typeof skills !== 'object') return;
    state.skills = { ...(state.skills || {}), ...skills };
    const directory = typeof skills.directory === 'string' ? skills.directory.trim() : '';
    if (directory) {
      $('#skillsCurrentDirectory').textContent = directory;
      skillsDirectoryInput.value = directory;
    }
    const libPath = typeof skills.library_path === 'string' && skills.library_path.trim() ? skills.library_path : '—';
    $('#skillsLibraryPath').textContent = libPath;
    $('#skillsStorageSize').textContent = bytesLabel(skills.storage_bytes);
    const sharedCount = Number(skills.shared_skill_count);
    $('#skillsSharedCount').textContent = Number.isFinite(sharedCount) && sharedCount >= 0 ? `${nf.format(sharedCount)} 个` : '—';
    const linkedCount = Number(skills.linked_deployments);
    $('#skillsLinkedCount').textContent = Number.isFinite(linkedCount) && linkedCount >= 0 ? `${nf.format(linkedCount)} 处` : '—';
    if (hasSkillsStorage()) skillsSection.hidden = false;
  }

  function applyDesktopSettings(desktop) {
    if (!desktopSection || !desktop || typeof desktop !== 'object') return;
    state.desktop = { ...(state.desktop || {}), ...desktop };
    const traySupported = desktop.tray_supported !== false;
    const autostartSupported = desktop.autostart_supported !== false;
    if (minimizeToTrayCheckbox) {
      minimizeToTrayCheckbox.checked = Boolean(desktop.minimize_to_tray);
      minimizeToTrayCheckbox.disabled = !traySupported;
    }
    if (launchAtStartupCheckbox) {
      launchAtStartupCheckbox.checked = Boolean(desktop.launch_at_startup);
      launchAtStartupCheckbox.disabled = !autostartSupported;
    }
    if (desktopBehaviorNote) {
      desktopBehaviorNote.textContent = desktop.minimize_to_tray
        ? '系统托盘已启用：单击托盘图标弹出实时用量悬浮面板，双击唤起主窗口；关闭窗口将自动隐藏并挂起渲染释放内存。'
        : '修改后立即生效；开启托盘后，单击托盘图标可弹出实时用量面板，双击唤起主窗口。';
    }
    if (hasDesktopBehavior()) desktopSection.hidden = false;
  }

  function applyMemoryStats(memory) {
    if (!desktopMemoryStatus) return;
    if (!memory || typeof memory !== 'object') {
      desktopMemoryStatus.textContent = '后端专用内存：—';
      return;
    }
    const privMb = Number(memory.private_mb);
    const wsMb = Number(memory.working_set_mb);
    const cacheEntries = Number(memory.dashboard_cache_entries ?? 0);
    const readers = Number(memory.total_readers ?? 0);
    if (Number.isFinite(privMb) && privMb >= 0 && Number.isFinite(wsMb) && wsMb >= 0) {
      desktopMemoryStatus.textContent = `后端专用内存：${privMb.toFixed(1)} MB（工作集 ${wsMb.toFixed(1)} MB · 缓存 ${cacheEntries} 项 · 读连接 ${readers} 个）`;
    } else if (Number.isFinite(wsMb) && wsMb >= 0) {
      desktopMemoryStatus.textContent = `后端工作集内存：${wsMb.toFixed(1)} MB（缓存 ${cacheEntries} 项 · 读连接 ${readers} 个）`;
    } else {
      desktopMemoryStatus.textContent = `后端缓存 ${cacheEntries} 项 · 读连接 ${readers} 个`;
    }
  }

  async function trimMemoryNow() {
    const api = bridge();
    if (!api || typeof api.trim_memory !== 'function' || state.busy) return;
    setBusy(true);
    setStatus('正在整理缓存并释放内存…');
    try {
      const result = await api.trim_memory();
      if (!result || !result.ok) {
        setStatus(result && result.error ? String(result.error) : '内存释放失败。', true);
        return;
      }
      if (result.after && typeof result.after === 'object') applyMemoryStats(result.after);
      const beforeMb = Number(result.before && result.before.working_set_mb);
      const afterMb = Number(result.after && result.after.working_set_mb);
      if (Number.isFinite(beforeMb) && Number.isFinite(afterMb)) {
        const saved = Math.max(0, beforeMb - afterMb);
        setStatus(saved >= 0.5
          ? `已释放内存 ${saved.toFixed(1)} MB（当前后端工作集 ${afterMb.toFixed(1)} MB）。`
          : `缓存与空闲连接已整理（当前后端工作集 ${afterMb.toFixed(1)} MB）。`);
      } else {
        setStatus('后端缓存与空闲数据库连接已清理。');
      }
    } catch (error) {
      setStatus(`释放内存失败。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function saveDesktopBehavior(changes) {
    const api = bridge();
    if (!hasDesktopBehavior(api) || state.busy) return;
    setBusy(true);
    setStatus('正在保存桌面设置…');
    try {
      const result = await api.save_desktop_settings(changes);
      if (result && result.settings && typeof result.settings === 'object') {
        applyDesktopSettings(result.settings);
      }
      if (!result || !result.ok) {
        setStatus(result && result.error ? String(result.error) : '无法保存桌面设置。', true);
        return;
      }
      const notes = [];
      if ('minimize_to_tray' in changes) {
        notes.push(changes.minimize_to_tray ? '已开启“关闭窗口时最小化到系统托盘”。' : '已关闭“最小化到系统托盘”，关闭窗口将直接退出。');
      }
      if ('launch_at_startup' in changes) {
        notes.push(changes.launch_at_startup ? '已开启开机自动启动。' : '已关闭开机自动启动。');
      }
      setStatus(notes.join(' ') || '桌面设置已保存。');
    } catch (error) {
      if (state.desktop) applyDesktopSettings(state.desktop);
      setStatus(`无法保存桌面设置。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  function applySettings(settings, { adoptCleanupDays = false } = {}) {
    if (!settings || typeof settings !== 'object') return;
    state.settings = { ...(state.settings || {}), ...settings };
    const directory = typeof settings.directory === 'string' ? settings.directory.trim() : '';
    if (directory) {
      $('#dataCurrentDirectory').textContent = directory;
      directoryInput.value = directory;
    }

    const databasePath = typeof settings.database_path === 'string' && settings.database_path.trim() ? settings.database_path : '—';
    $('#dataDatabasePath').textContent = databasePath;
    $('#dataDatabaseSize').textContent = bytesLabel(settings.database_bytes);
    const requestCount = Number(settings.request_count);
    $('#dataRequestCount').textContent = Number.isFinite(requestCount) && requestCount >= 0 ? nf.format(requestCount) : '—';
    const earliest = typeof settings.earliest_day === 'string' && settings.earliest_day ? settings.earliest_day : '';
    const latest = typeof settings.latest_day === 'string' && settings.latest_day ? settings.latest_day : '';
    $('#dataHistoryRange').textContent = earliest && latest ? `${earliest} 至 ${latest}` : '暂无记录';

    const savedDays = Number(settings.cleanup_days);
    if (adoptCleanupDays && Number.isInteger(savedDays) && savedDays >= 1 && savedDays <= 36500) {
      daysInput.value = String(savedDays);
      state.cleanupDaysTouched = false;
    }
  }

  function clearPreview() {
    state.preview = null;
    const preview = $('#dataCleanupPreview');
    preview.hidden = true;
    $('#cleanupPreviewSummary').textContent = '';
    $('#cleanupRequestCount').textContent = '0';
    $('#cleanupSnapshotCount').textContent = '0';
    $('#cleanupPreviewEmpty').hidden = true;
    $('#dataCleanupConfirm').hidden = true;
  }

  function refreshDashboard() {
    document.dispatchEvent(new CustomEvent('data-settings:refresh'));
  }

  async function readSettings() {
    const api = bridge();
    if (!api) return;
    setBusy(true);
    setStatus('正在读取数据设置…');
    try {
      const result = await api.get_data_settings();
      if (!result || !result.ok || !result.settings || typeof result.settings !== 'object') {
        setStatus(result && result.error ? String(result.error) : '无法读取数据设置；当前保存位置未更改。', true);
        return;
      }
      applySettings(result.settings, { adoptCleanupDays: !state.cleanupDaysTouched });
      if (result.skills && typeof result.skills === 'object') applySkillsSettings(result.skills);
      if (result.desktop && typeof result.desktop === 'object') applyDesktopSettings(result.desktop);
      if (result.memory && typeof result.memory === 'object') applyMemoryStats(result.memory);
      setStatus('');
    } catch (error) {
      setStatus(`无法读取数据设置；当前保存位置未更改。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function openDialog({ focusSkills = false } = {}) {
    if (!bridge() || dialog.open || state.busy) return;
    state.returnFocus = document.activeElement;
    clearPreview();
    setStatus('');
    if (skillsSection) skillsSection.hidden = !hasSkillsStorage();
    if (desktopSection) desktopSection.hidden = !hasDesktopBehavior();
    dialog.showModal();
    await readSettings();
    if (focusSkills && skillsSection && !skillsSection.hidden && skillsDirectoryInput) {
      skillsDirectoryInput.scrollIntoView({ block: 'center' });
      skillsDirectoryInput.focus();
    }
  }

  async function chooseDirectory() {
    const api = bridge();
    if (!api || state.busy) return;
    const previousInput = directoryInput.value;
    setBusy(true);
    setStatus('正在打开文件夹选择器…');
    try {
      const result = await api.choose_data_directory();
      if (result && result.cancelled) {
        directoryInput.value = previousInput;
        setStatus('已取消选择，当前保存位置未更改。');
      } else if (!result || !result.ok) {
        directoryInput.value = previousInput;
        setStatus(result && result.error ? String(result.error) : '无法选择文件夹；当前保存位置未更改。', true);
      } else if (typeof result.path !== 'string' || !result.path.trim()) {
        directoryInput.value = previousInput;
        setStatus('未收到有效文件夹路径；当前保存位置未更改。', true);
      } else {
        directoryInput.value = result.path;
        directoryInput.setAttribute('aria-invalid', 'false');
        setStatus('已选择新目录；点击“保存并迁移”后才会更改保存位置。');
      }
    } catch (error) {
      directoryInput.value = previousInput;
      setStatus(`无法选择文件夹；当前保存位置未更改。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function saveDirectory() {
    const api = bridge();
    if (!api || state.busy) return;
    const directory = directoryInput.value.trim();
    if (!directory || !isAbsolutePath(directory)) {
      directoryInput.setAttribute('aria-invalid', 'true');
      setStatus('请输入完整的目录路径，或点击“选择文件夹”。', true);
      directoryInput.focus();
      return;
    }
    directoryInput.setAttribute('aria-invalid', 'false');
    if (directory === currentDirectory()) {
      setStatus('保存位置没有变化。');
      return;
    }

    const oldDirectory = currentDirectory();
    setBusy(true);
    setStatus('正在迁移历史数据…');
    try {
      const result = await api.set_data_directory(directory);
      if (!result || !result.ok) {
        if (oldDirectory) directoryInput.value = oldDirectory;
        setStatus(result && result.error ? String(result.error) : '迁移失败；当前保存位置未更改。', true);
        return;
      }
      const responseSettings = result.settings && typeof result.settings === 'object' ? result.settings : {};
      const responseDirectory = typeof responseSettings.directory === 'string' && responseSettings.directory.trim() ? responseSettings.directory : directory;
      applySettings({ ...(state.settings || {}), ...responseSettings, directory: responseDirectory }, { adoptCleanupDays: false });
      const savedDirectory = currentDirectory() || directory;
      directoryInput.value = savedDirectory;
      const previousPath = typeof result.previous_path === 'string' && result.previous_path.trim() ? `\n迁移前位置：${result.previous_path}` : '';
      setStatus(`保存位置已迁移到：${savedDirectory}\n历史数据已跟随迁移，旧目录备份已保留，可用于恢复。${previousPath}`);
      refreshDashboard();
    } catch (error) {
      if (oldDirectory) directoryInput.value = oldDirectory;
      setStatus(`迁移失败；当前保存位置未更改。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function chooseSkillsDirectory() {
    const api = bridge();
    if (!hasSkillsStorage(api) || state.busy) return;
    const previousInput = skillsDirectoryInput.value;
    setBusy(true);
    setStatus('正在打开文件夹选择器…');
    try {
      const result = await api.choose_skills_storage_directory();
      if (result && result.cancelled) {
        skillsDirectoryInput.value = previousInput;
        setStatus('已取消选择，当前技能库保存位置未更改。');
      } else if (!result || !result.ok) {
        skillsDirectoryInput.value = previousInput;
        setStatus(result && result.error ? String(result.error) : '无法选择文件夹；当前技能库保存位置未更改。', true);
      } else if (typeof result.path !== 'string' || !result.path.trim()) {
        skillsDirectoryInput.value = previousInput;
        setStatus('未收到有效文件夹路径；当前技能库保存位置未更改。', true);
      } else {
        skillsDirectoryInput.value = result.path;
        skillsDirectoryInput.setAttribute('aria-invalid', 'false');
        setStatus('已选择新目录；点击“保存并迁移”后才会迁移技能库。');
      }
    } catch (error) {
      skillsDirectoryInput.value = previousInput;
      setStatus(`无法选择文件夹；当前技能库保存位置未更改。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function saveSkillsDirectory() {
    const api = bridge();
    if (!hasSkillsStorage(api) || state.busy) return;
    const directory = skillsDirectoryInput.value.trim();
    if (!directory || !isAbsolutePath(directory)) {
      skillsDirectoryInput.setAttribute('aria-invalid', 'true');
      setStatus('请输入完整的技能库目录路径，或点击“选择文件夹”。', true);
      skillsDirectoryInput.focus();
      return;
    }
    skillsDirectoryInput.setAttribute('aria-invalid', 'false');
    if (directory === currentSkillsDirectory()) {
      setStatus('技能库保存位置没有变化。');
      return;
    }
    const oldDirectory = currentSkillsDirectory();
    const removeOld = Boolean(skillsRemoveOldCheckbox && skillsRemoveOldCheckbox.checked);
    setBusy(true);
    setStatus('正在迁移技能库并更新目录联接，请稍候…');
    try {
      const result = await api.set_skills_storage_directory(directory, removeOld);
      if (!result || !result.ok) {
        if (oldDirectory) skillsDirectoryInput.value = oldDirectory;
        setStatus(result && result.error ? String(result.error) : '技能库迁移失败；当前保存位置未更改。', true);
        return;
      }
      if (result.settings && typeof result.settings === 'object') applySkillsSettings(result.settings);
      const savedDirectory = currentSkillsDirectory() || directory;
      const lines = [`技能库已迁移到：${savedDirectory}`];
      const relinked = Number(result.relinked);
      if (Number.isFinite(relinked) && relinked > 0) lines.push(`已自动更新 ${nf.format(relinked)} 处目录联接。`);
      const skipped = Array.isArray(result.skipped_links) ? result.skipped_links.length : 0;
      if (skipped > 0) lines.push(`有 ${nf.format(skipped)} 处未验证的联接未改动，请手动核对。`);
      if (result.cleanup_warning) lines.push(String(result.cleanup_warning));
      else if (result.old_removed) lines.push('已清理旧位置的技能库文件。');
      else if (!removeOld) lines.push('已保留旧位置的技能库文件。');
      setStatus(lines.join('\n'));
      document.dispatchEvent(new CustomEvent('skills-storage:changed', { detail: { directory: savedDirectory } }));
    } catch (error) {
      if (oldDirectory) skillsDirectoryInput.value = oldDirectory;
      setStatus(`技能库迁移失败；当前保存位置未更改。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function previewCleanup() {
    const api = bridge();
    if (!api || state.busy) return;
    const days = validDays();
    if (days === null) return;
    clearPreview();
    setBusy(true);
    setStatus('正在预览清理范围…');
    try {
      const result = await api.preview_data_cleanup(days);
      const preview = result && result.preview;
      const requestCount = Number(preview && preview.request_count);
      const snapshotCount = Number(preview && preview.snapshot_count);
      if (!result || !result.ok) {
        setStatus(result && result.error ? String(result.error) : '无法预览清理范围，请重试。', true);
        return;
      }
      if (!preview || typeof preview.cutoff_day !== 'string' || !preview.cutoff_day.trim() || !Number.isFinite(requestCount) || requestCount < 0 || !Number.isFinite(snapshotCount) || snapshotCount < 0) {
        setStatus('清理预览未返回有效的截止日期或记录数量。', true);
        return;
      }
      state.preview = { days, cutoff_day: preview.cutoff_day, request_count: requestCount, snapshot_count: snapshotCount };
      $('#cleanupPreviewSummary').textContent = `严格早于 ${preview.cutoff_day} 的记录（截止日期当天保留）`;
      $('#cleanupRequestCount').textContent = nf.format(requestCount);
      $('#cleanupSnapshotCount').textContent = nf.format(snapshotCount);
      $('#dataCleanupPreview').hidden = false;
      const empty = requestCount === 0 && snapshotCount === 0;
      $('#cleanupPreviewEmpty').hidden = !empty;
      $('#dataCleanupConfirm').hidden = empty;
      setStatus(empty ? `预览完成：${preview.cutoff_day} 前没有记录，无需清理。` : '预览完成；请核对截止日期和记录数量，再确认清理。');
    } catch (error) {
      setStatus(`预览清理失败。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  async function confirmCleanup() {
    const api = bridge();
    if (!api || state.busy) return;
    if (!state.preview) {
      setStatus('请先预览清理范围。', true);
      return;
    }
    const days = validDays();
    if (days === null) return;
    if (days !== state.preview.days) {
      clearPreview();
      setStatus('天数已变化，请重新预览清理范围。', true);
      return;
    }

    const preview = { ...state.preview };
    setBusy(true);
    setStatus('正在清理历史数据并创建备份…');
    try {
      const result = await api.clean_history(preview.days, preview.cutoff_day);
      if (!result || !result.ok) {
        setStatus(result && result.error ? String(result.error) : '清理失败，历史数据未更改。', true);
        return;
      }
      if (result.settings && typeof result.settings === 'object') applySettings(result.settings, { adoptCleanupDays: false });
      state.cleanupDaysTouched = false;
      daysInput.value = String(preview.days);
      const deletedRequests = Number(result.deleted_requests);
      const deletedSnapshots = Number(result.deleted_snapshots);
      const requests = Number.isFinite(deletedRequests) && deletedRequests >= 0 ? deletedRequests : preview.request_count;
      const snapshots = Number.isFinite(deletedSnapshots) && deletedSnapshots >= 0 ? deletedSnapshots : preview.snapshot_count;
      const backupPath = typeof result.backup_path === 'string' && result.backup_path.trim() ? result.backup_path : '备份路径未提供';
      const spaceNote = result.space_reclaimed === false ? '\n历史已清理，空间回收暂未完成。' : '';
      clearPreview();
      setStatus(`已清理严格早于 ${preview.cutoff_day} 的数据：删除请求 ${nf.format(requests)} 条、相关历史记录 ${nf.format(snapshots)} 条。\n备份路径：${backupPath}\n这次截止日期前的数据不会从原日志再次导入；备份可恢复。${spaceNote}`);
      refreshDashboard();
    } catch (error) {
      setStatus(`清理失败。${messageOf(error, '') ? ` ${messageOf(error, '')}` : ''}`, true);
    } finally {
      setBusy(false);
    }
  }

  function bindEvents() {
    openButton.addEventListener('click', () => openDialog());
    $('#dataSettingsCloseIcon').addEventListener('click', () => dialog.close());
    $('#dataSettingsCloseButton').addEventListener('click', () => dialog.close());
    $('#chooseDataDirectoryButton').addEventListener('click', chooseDirectory);
    $('#saveDataDirectoryButton').addEventListener('click', saveDirectory);
    if ($('#chooseSkillsDirectoryButton')) $('#chooseSkillsDirectoryButton').addEventListener('click', chooseSkillsDirectory);
    if ($('#saveSkillsDirectoryButton')) $('#saveSkillsDirectoryButton').addEventListener('click', saveSkillsDirectory);
    if (minimizeToTrayCheckbox) {
      minimizeToTrayCheckbox.addEventListener('change', () => {
        void saveDesktopBehavior({ minimize_to_tray: Boolean(minimizeToTrayCheckbox.checked) });
      });
    }
    if (launchAtStartupCheckbox) {
      launchAtStartupCheckbox.addEventListener('change', () => {
        void saveDesktopBehavior({ launch_at_startup: Boolean(launchAtStartupCheckbox.checked) });
      });
    }
    if (trimMemoryButton) {
      trimMemoryButton.addEventListener('click', () => {
        void trimMemoryNow();
      });
    }
    $('#previewCleanupButton').addEventListener('click', previewCleanup);
    $('#confirmCleanupButton').addEventListener('click', confirmCleanup);
    $('#cancelCleanupButton').addEventListener('click', () => {
      if (state.busy) return;
      clearPreview();
      setStatus('已取消，历史数据未更改。');
    });
    directoryInput.addEventListener('input', () => {
      directoryInput.setAttribute('aria-invalid', 'false');
      setStatus('');
    });
    if (skillsDirectoryInput) {
      skillsDirectoryInput.addEventListener('input', () => {
        skillsDirectoryInput.setAttribute('aria-invalid', 'false');
        setStatus('');
      });
    }
    document.addEventListener('data-settings:open-skills-location', () => {
      void openDialog({ focusSkills: true });
    });
    daysInput.addEventListener('input', () => {
      state.cleanupDaysTouched = true;
      daysInput.setAttribute('aria-invalid', 'false');
      clearPreview();
      setStatus('');
    });
    dialog.addEventListener('close', () => {
      clearPreview();
      setStatus('');
      if (state.returnFocus && state.returnFocus.isConnected) state.returnFocus.focus();
      state.returnFocus = null;
    });
  }

  function initialize() {
    const api = bridge();
    if (api) {
      openButton.hidden = false;
      if (skillsSection) skillsSection.hidden = !hasSkillsStorage(api);
      if (desktopSection) desktopSection.hidden = !hasDesktopBehavior(api);
    }
  }

  bindEvents();
  window.addEventListener('pywebviewready', initialize);
  initialize();
})();
