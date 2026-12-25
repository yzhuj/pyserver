import {call,on} from '/PyServer.js';

const name = location.pathname.slice(1);
const message = document.getElementById('message');
const detail = document.getElementById('detail');
message.textContent = 'Opening ' + name + '…';
function show(app) {
  if (app.state === 'running') {
    location.replace('http://127.0.0.1:' + app.port + '/');
  } else if (app.state === 'failed' || app.state === 'stopped') {
    message.textContent = name + ' stopped';
    detail.textContent = app.error || 'Return to the dashboard to try again.';
  } else if (app.notice) {
    detail.textContent = app.notice;
  }
}

try {
  const app = await call('control',{name,action:'start'});
  if (app.state === 'running') show(app);
  else {
    on('app/' + name, show);
    on('apps', names => {
      if (!names.includes(name)) show({state:'stopped', error:'This app has been removed.'});
    });
  }
} catch (err) {
  message.textContent = 'Could not start ' + name;
  detail.textContent = err.message;
}
