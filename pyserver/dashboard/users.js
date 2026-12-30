import {call, on, onConnect, onGap} from '/pyserver.js';

const $ = id => document.getElementById(id);
const userDialog = $('userDialog');
const browserDialog = $('browserDialog');
let browserUser = '';
let users = {};
let revision = 0;

function createUserRow(name) {
  const row = document.createElement('article');
  const label = document.createElement('strong');
  label.dir = 'auto';
  label.textContent = name;
  const edit = document.createElement('button');
  edit.textContent = 'App access';
  edit.onclick = () => editUser(name, users[name]);
  const browsers = document.createElement('button');
  browsers.onclick = () => {
    browserUser = name;
    $('browserUser').textContent = name;
    $('browserForm').reset();
    $('browserError').textContent = '';
    renderBrowsers(name, users[name].keys);
    browserDialog.showModal();
    $('browserKey').focus();
  };
  const actions = document.createElement('div');
  actions.className = 'controls';
  actions.append(edit, browsers);
  row.append(label, actions);
  return {row, browsers};
}

const userRows = new Map();
async function loadUsers() {
  const request = ++revision;
  try {
    const data = await call('users');
    if (request !== revision) return;
    users = data.users;
    $('usersError').textContent = '';
    if (browserDialog.open) {
      if (Object.hasOwn(users, browserUser)) renderBrowsers(browserUser, users[browserUser].keys);
      else browserDialog.close();
    }
    for (const [name, {row}] of userRows) {
      if (!Object.hasOwn(users, name)) {
        row.remove();
        userRows.delete(name);
      }
    }
    const list = $('users');
    for (const [index, name] of Object.keys(users).sort().entries()) {
      if (!userRows.has(name)) {
        const entry = createUserRow(name);
        userRows.set(name, entry);
        list.insertBefore(entry.row, list.children.item(index));
      }
      const {browsers} = userRows.get(name);
      const text = 'Browsers (' + Object.keys(users[name].keys).length + ')';
      if (browsers.textContent !== text) browsers.textContent = text;
    }
  } catch (err) {
    if (request === revision) $('usersError').textContent = err.message;
  }
}

function renderBrowsers(name, keys) {
  const list = $('browserList');
  list.replaceChildren();
  if (!Object.keys(keys).length) {
    const empty = document.createElement('p');
    empty.textContent = 'No authorized browsers.';
    list.append(empty);
  }
  for (const [label, key] of Object.entries(keys)) {
    const row = document.createElement('div');
    row.className = 'browserRow';
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = label;
    const code = document.createElement('code');
    code.textContent = key;
    details.append(summary, code);
    const revoke = document.createElement('button');
    revoke.textContent = 'Revoke';
    revoke.onclick = async () => {
      if (!confirm('Revoke ' + label + ' for ' + name + '? This disconnects that browser.')) return;
      revoke.disabled = true;
      $('browserError').textContent = '';
      try {
        await call('revoke_browser', {name, key});
      } catch (err) {
        $('browserError').textContent = err.message;
        revoke.disabled = false;
      }
    };
    row.append(details, revoke);
    list.append(row);
  }
}

$('closeBrowsers').onclick = () => browserDialog.close();
$('browserForm').onsubmit = async event => {
  event.preventDefault();
  const name = browserUser;
  const key = $('browserKey').value.trim();
  const label = $('browserLabel').value.trim();
  $('authorizeBrowser').disabled = true;
  $('browserError').textContent = '';
  try {
    await call('authorize_browser', {name, key, label});
    if (name === browserUser) $('browserForm').reset();
  } catch (err) {
    if (name === browserUser) $('browserError').textContent = err.message;
  } finally {
    $('authorizeBrowser').disabled = false;
  }
};

// Filters only change the view. Save always sends the complete draft.
const grants = new Set();
let applications = [];

export function setApplications(sorted, current) {
  applications = sorted;
  if (userDialog.open) {
    for (const name of grants) if (!current.has(name)) grants.delete(name);
    renderGrants();
  }
}

const search = $('grantSearch');
const allApps = $('allApps');
const grantList = $('grantList');

function updateCount() {
  const count = allApps.checked ? applications.length : grants.size;
  $('grantCount').textContent = count + ' of ' + applications.length + ' assigned';
}

function renderGrants() {
  updateCount();
  $('appPicker').hidden = allApps.checked;
  if (allApps.checked) return;
  const query = search.value.trim().toLowerCase().replace(/^\//, '');
  grantList.replaceChildren();
  for (const name of applications) {
    if (!name.includes(query)) continue;
    const label = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = grants.has(name);
    box.onchange = () => {
      if (box.checked) grants.add(name);
      else grants.delete(name);
      updateCount();
    };
    label.append(box, '/' + name);
    grantList.append(label);
  }
  if (!grantList.childElementCount) {
    grantList.textContent = applications.length ? 'No matches' : 'No apps registered';
  }
}

allApps.onchange = renderGrants;
search.oninput = () => {
  renderGrants();
  grantList.scrollTop = 0;
};
search.onkeydown = event => {
  if (event.key === 'Enter' && !event.isComposing) event.preventDefault();
};

function editUser(name = '', user = {apps:[]}) {
  $('userError').textContent = '';
  $('userHeading').textContent = name ? 'App access' : 'Add user';
  $('username').value = name;
  $('username').readOnly = !!name;
  allApps.checked = user.apps.includes('*');
  allApps.autofocus = !!name && allApps.checked;
  search.autofocus = !!name && !allApps.checked;
  $('deleteUser').hidden = !name;
  grants.clear();
  // Switching from All apps to a fixed list starts with today's registrations.
  for (const app of allApps.checked ? applications : user.apps) grants.add(app);
  search.value = '';
  renderGrants();
  userDialog.showModal();
  userDialog.scrollTop = grantList.scrollTop = 0;
}
$('addUser').onclick = () => editUser();
$('cancelUser').onclick = () => userDialog.close();
$('deleteUser').onclick = async () => {
  const name = $('username').value;
  if (!confirm('Remove ' + name + ' and revoke all their browser keys?')) return;
  try {
    await call('remove_user', {name});
    userDialog.close();
  } catch (err) {
    $('userError').textContent = err.message;
  }
};
$('userForm').onsubmit = async event => {
  event.preventDefault();
  const apps = allApps.checked ? ['*'] : [...grants];
  $('saveUser').disabled = true;
  try {
    await call('save_user', {name:$('username').value.trim(), apps, create:!$('username').readOnly});
    userDialog.close();
  } catch (err) {
    $('userError').textContent = err.message;
  } finally {
    $('saveUser').disabled = false;
  }
};
// The manager signals edits from every dashboard and remote browser, including this tab.
onConnect(loadUsers);
on('users_changed', loadUsers);
onGap(loadUsers);
