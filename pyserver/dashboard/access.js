import {identity, post, authenticate} from '/_identity.js';
const $ = id => document.getElementById(id);
async function check() {
  $('check').disabled = true;
  try {
    let result = await fetch('/auth/apps');
    if (result.status === 401) {
      const key = await authenticate();
      if (key) {
        $('status').textContent = '';
        $('approval').hidden = false;
        $('key').value = key;
        return;
      }
      result = await fetch('/auth/apps');
    }
    if (!result.ok) throw Error();
    if (location.pathname !== '/') return location.reload();
    const {name, apps} = await result.json();
    $('approval').hidden = true;
    $('forget').hidden = false;
    $('status').textContent = name + ' · ' + (apps.length ? location.host : 'No applications assigned');
    $('apps').replaceChildren();
    for (const app of apps) {
      const row = document.createElement('article');
      const link = document.createElement('a');
      link.textContent = '/' + app;
      link.href = '/' + app + '/';
      row.append(link);
      $('apps').append(row);
    }
  } catch {
    $('status').textContent = 'Could not check access. Allow site storage and cookies, then refresh.';
  } finally {
    $('check').disabled = false;
  }
}

$('copy').onclick = async () => {
  try {
    await navigator.clipboard.writeText($('key').value);
    $('copy').textContent = 'Copied';
  } catch {
    $('key').select();
  }
};
$('check').onclick = check;
$('forget').onclick = async () => {
  if (!confirm('Revoke this browser and delete its key? You will need approval to reconnect.')) return;
  $('forget').disabled = true;
  try {
    let result = await post('forget', {});
    // The page may have been left open past the session lifetime.
    if (result.status === 401) {
      const unapproved = await authenticate();
      result = unapproved ? null : await post('forget', {});
    }
    if (result && !result.ok) throw Error();
    await identity(true);
    location.replace('/');
  } catch {
    $('status').textContent = 'Could not forget this browser. Refresh and try again.';
    $('forget').disabled = false;
  }
};
check();
