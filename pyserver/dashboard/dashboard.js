import {call, on, onConnect, onDisconnect} from '/pyserver.js';
import {setApplications} from './users.js';

const $ = id => document.getElementById(id);
const rows = new Map();
onConnect(() => { $('connection').hidden = true; });
onDisconnect(() => {
  $('network').hidden = true;
  $('connection').textContent = 'Disconnected · Retrying…';
  $('connection').hidden = false;
});

on('network', network => {
  for (const name of ['admin', 'remote', 'proxy']) {
    const {host, port, enabled, origin} = network[name];
    const [, state, address, url] = $(name + 'Listener').cells;
    state.className = enabled ? 'enabled' : 'disabled';
    state.textContent = enabled ? 'On' : 'Off';
    address.textContent = host + ':' + port;
    url.textContent = origin || '';
  }
  $('network').hidden = false;
});

$('viewIni').onclick = async () => {
  $('iniPath').textContent = '';
  $('iniText').textContent = '';
  $('iniNotice').textContent = 'Loading…';
  $('iniDialog').showModal();
  try {
    const ini = await call('view_ini');
    $('iniPath').textContent = ini.path;
    $('iniText').textContent = ini.text;
    $('iniNotice').textContent = ini.changed ? 'Settings on disk have changed. Restart pyserver to apply them.' : '';
  } catch (err) {
    $('iniNotice').textContent = err.message;
  }
};
$('closeIni').onclick = () => $('iniDialog').close();

$('editIni').onclick = async () => {
  const button = $('editIni');
  const notice = $('editNotice');
  button.disabled = true;
  notice.hidden = false;
  notice.className = 'info';
  notice.textContent = 'Opening the INI file…';
  try {
    await call('edit_ini');
    notice.textContent = 'Save your changes in the editor, then restart pyserver to apply them.';
  } catch (err) {
    notice.className = 'error';
    notice.textContent = err.message;
  } finally {
    button.disabled = false;
  }
};

const removeName = $('removeName');
const removal = $('removal');
const confirmRemove = $('confirmRemove');
removeName.onchange = () => { confirmRemove.disabled = !removeName.value; };
$('remove').onclick = () => {
  removeName.value = '';
  confirmRemove.disabled = true;
  $('manageError').hidden = true;
  removal.showModal();
};
$('cancelRemove').onclick = () => removal.close();
$('removeForm').onsubmit = async event => {
  event.preventDefault();
  const name = removeName.value;
  if (!name || confirmRemove.disabled) return;
  $('manageError').hidden = true;
  confirmRemove.disabled = true;
  try {
    await call('unregister', {name});
    removal.close();
  } catch (err) {
    $('manageError').textContent = err.message;
    $('manageError').hidden = false;
  } finally {
    removeName.onchange();
  }
};

const running = new Set();
const starting = new Set();
const stopAll = $('stopAll');
let stoppingAll = false;

function updateSummary() {
  $('summary').textContent = rows.size ? running.size + ' of ' + rows.size + ' running' :
    'Choose Add app to register your first folder.';
  stopAll.disabled = stoppingAll || (!running.size && !starting.size);
}

stopAll.onclick = async () => {
  stoppingAll = true;
  stopAll.disabled = true;
  $('stopError').hidden = true;
  try {
    await call('stop_all');
  } catch (err) {
    $('stopError').textContent = err.message;
    $('stopError').hidden = false;
  } finally {
    stoppingAll = false;
    updateSummary();
  }
};

const dialog = $('registration');
const folder = $('folder');
const venv = $('venv');
const shortcut = $('name');
const pickerStatus = $('pickerStatus');
let suggested = '';
let registration = 0;
$('prefix').textContent = location.host + '/';
$('add').onclick = () => {
  registration++;
  $('form').reset();
  pickerStatus.hidden = !$('browse').disabled;
  $('problem').textContent = '';
  suggested = '';
  dialog.showModal();
};
$('cancel').onclick = () => dialog.close();
folder.oninput = () => {
  const leaf = folder.value.trim().split(/[\\/]/).filter(Boolean).pop() || '';
  const slug = leaf.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
  if (!shortcut.value || shortcut.value === suggested) shortcut.value = slug;
  suggested = slug;
};
async function browse(input) {
  const current = registration;
  const original = input.value;
  let notice = '';
  $('browse').disabled = $('browseVenv').disabled = true;
  $('problem').textContent = '';
  pickerStatus.textContent = 'Waiting for the folder picker on the computer running pyserver…';
  pickerStatus.hidden = false;
  try {
    const path = await call('choose_folder', {venv:input === venv});
    if (!dialog.open || current !== registration || input.value !== original) return;
    if (!path) {
      notice = 'Folder selection canceled.';
      return;
    }
    input.value = path;
    if (input === folder) {
      folder.oninput();
      shortcut.select();
    }
  } catch (err) {
    if (dialog.open && current === registration) $('problem').textContent = err.message;
  } finally {
    $('browse').disabled = $('browseVenv').disabled = false;
    pickerStatus.textContent = notice;
    pickerStatus.hidden = !notice;
  }
}
$('browse').onclick = () => browse(folder);
$('browseVenv').onclick = () => browse(venv);
$('form').onsubmit = async event => {
  event.preventDefault();
  $('save').disabled = true;
  try {
    await call('register', {folder:folder.value, name:shortcut.value.trim(), venv:venv.value.trim()});
    dialog.close();
  } catch (err) {
    $('problem').textContent = err.message;
  } finally {
    $('save').disabled = false;
  }
};

function create(name, index) {
  const row = $('row').content.firstElementChild.cloneNode(true);
  const link = row.querySelector('a');
  const shortcut = '/' + name;
  link.href = shortcut + '/';
  link.textContent = shortcut;
  row.onclick = async event => {
    const action = event.target.dataset.action;
    if (!action) return;
    try {
      await call('control',{name,action});
    } catch (err) {
      const warning = row.querySelector('.error');
      warning.textContent = err.message;
      warning.hidden = false;
    }
  };
  const apps = $('apps');
  apps.insertBefore(row, apps.children.item(index));
  const option = new Option(name, name);
  option.disabled = true;
  removeName.add(option, index + 1); // Keep the placeholder first.
  const entry = {row, option};
  rows.set(name, entry);
  row.hidden = true;
  entry.unlisten = on('app/' + name, app => update(entry, app));
}

function update({row, option}, app) {
  const live = app.state === 'running';
  const stateChanged = row.dataset.state !== app.state;
  const details = [app.state];
  if (app.pid) details.push('PID ' + app.pid);
  if (live) details.push('Port ' + app.port, app.clients + (app.clients === 1 ? ' client' : ' clients'),
                         'Started in ' + app.ms + ' ms');
  row.querySelector('.info').textContent = details.join('  ·  ');
  const warning = row.querySelector('.error');
  warning.textContent = app.error || app.notice;
  warning.hidden = !warning.textContent;
  // A failed app can finish cleanup and lose its PID without changing state.
  if (!stateChanged && option.disabled === !!app.pid) return;

  row.hidden = false;
  row.dataset.state = app.state;
  row.querySelector('h2').title = app.path + '\n' + app.environment;
  if (live) running.add(app.name);
  else running.delete(app.name);
  if (app.state === 'starting') starting.add(app.name);
  else starting.delete(app.name);
  updateSummary();
  option.disabled = !!app.pid;
  option.text = app.name + (app.pid ? ' (stop first)' : '');
  if (option.disabled && option.selected) {
    removeName.value = '';
    removeName.onchange();
  }
  row.querySelector('.controls').hidden = !app.pid;
  row.querySelector('[data-action=restart]').hidden = !live;
  row.querySelector('[data-action=stop]').disabled = app.state === 'stopping';
}

const placeholder = new Option('Select app to remove', '');
removeName.add(placeholder);
on('apps', names => {
  const current = new Set(names);
  for (const [name, entry] of rows) {
    if (!current.has(name)) {
      entry.unlisten();
      entry.row.remove();
      entry.option.remove();
      rows.delete(name);
      running.delete(name);
      starting.delete(name);
    }
  }
  const sorted = [...names].sort();
  for (const [index, name] of sorted.entries()) {
    if (!rows.has(name)) create(name, index);
  }
  setApplications(sorted, current);
  $('remove').disabled = !names.length;
  if (!names.length && removal.open) removal.close();
  removeName.onchange();
  updateSummary();
});
