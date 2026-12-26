import {call,on,onConnect,onDisconnect} from '/PyServer.js';

const $ = id => document.getElementById(id);
const rows = new Map();
onConnect(() => { $('connection').textContent = location.host; });
onDisconnect(() => { $('connection').textContent = 'Disconnected · Retrying…'; });

$('viewIni').onclick = async () => {
  $('iniPath').textContent = '';
  $('iniText').textContent = '';
  $('iniNotice').textContent = 'Loading…';
  $('iniDialog').showModal();
  try {
    const ini = await call('view_ini');
    $('iniPath').textContent = ini.path;
    $('iniText').textContent = ini.text;
    $('iniNotice').textContent = ini.changed ? 'Settings on disk have changed. Restart PyServer to apply them.' : '';
  } catch (err) {
    $('iniNotice').textContent = err.message;
  }
};
$('closeIni').onclick = () => $('iniDialog').close();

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
const stopAll = $('stopAll');
let stoppingAll = false;

function updateSummary() {
  $('summary').textContent = rows.size ? running.size + ' of ' + rows.size + ' running' :
    'Choose Add app to register your first folder.';
  stopAll.disabled = stoppingAll || (!running.size && !$('apps').querySelector('[data-state=starting]'));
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
let suggested = '';
$('prefix').textContent = location.host + '/';
$('add').onclick = () => {
  $('form').reset();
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
  $('browse').disabled = $('browseVenv').disabled = true;
  $('problem').textContent = '';
  try {
    const path = await call('choose_folder', {venv:input === venv});
    if (path && dialog.open) {
      input.value = path;
      if (input === folder) {
        folder.oninput();
        shortcut.select();
      }
    }
  } catch (err) {
    $('problem').textContent = err.message;
  } finally {
    $('browse').disabled = $('browseVenv').disabled = false;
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

function create(name) {
  const row = $('row').content.firstElementChild.cloneNode(true);
  const link = row.querySelector('a');
  const shortcut = '/' + name;
  link.href = shortcut;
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
  $('apps').append(row);
  const option = new Option(name, name);
  option.disabled = true;
  removeName.add(option);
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
  if (!stateChanged) return;

  row.hidden = false;
  row.dataset.state = app.state;
  row.querySelector('h2').title = app.path + '\n' + app.environment;
  if (live) running.add(app.name);
  else running.delete(app.name);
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
    }
  }
  for (const name of names) {
    if (!rows.has(name)) create(name);
  }
  $('remove').disabled = !names.length;
  if (!names.length && removal.open) removal.close();
  removeName.onchange();
  updateSummary();
});
