import {call, on, onConnect, onDisconnect, onGap} from '/PyServer.js';
const $ = id => document.getElementById(id);
const canvas = document.querySelector('canvas');
const buttons = document.querySelectorAll('#shapes button');
const samples = [];
let running = false, online = false;

function draw() {
  const scale = window.devicePixelRatio || 1;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  canvas.width = w * scale;
  canvas.height = h * scale;
  const ctx = canvas.getContext('2d');
  ctx.scale(scale, scale);
  const x = t => 42 + t * (w - 62);
  const y = v => 10 + (5 - v) * (h - 40) / 10;
  ctx.font = '12px monospace';
  ctx.fillStyle = '#63778d';
  for (let v = -5; v <= 5; v++) {
    ctx.fillText(v + ' V', 0, y(v) + 4);
    ctx.fillStyle = v ? '#e5ebf1' : '#b6c3d2';
    ctx.fillRect(x(0), y(v), w - 62, 1);
    ctx.fillStyle = '#63778d';
  }
  ctx.textAlign = 'center';
  for (let i = 0; i <= 6; i++) {
    ctx.fillStyle = '#e5ebf1';
    ctx.fillRect(x(i/6), 10, 1, h - 40);
    ctx.fillStyle = '#63778d';
    if (w > 440 || !(i % 2)) ctx.fillText(i === 6 ? 'Now' : (i/2 - 3) + 's', x(i/6), h - 5);
  }
  ctx.strokeStyle = '#008674';
  ctx.lineWidth = 2.4;
  ctx.beginPath();
  samples.forEach((value,i) => ctx.lineTo(x((600 - samples.length + i)/599), y(value)));
  ctx.stroke();
}
new ResizeObserver(draw).observe(canvas);

function status() {
  $('status').textContent = !online ? 'Reconnecting' : running ? 'Live' : 'Paused';
  $('status').classList.toggle('off', !online || !running);
  $('toggle').textContent = running ? 'Pause stream' : 'Resume stream';
  $('toggle').disabled = !online;
  $('capture').disabled = !online || submitting;
}

let submitting = false;

function logChange(text, list = $('activity'), limit = 5) {
  if (!list.querySelector('time')) list.replaceChildren();
  const row = document.createElement('li');
  const time = document.createElement('time');
  time.textContent = new Date().toLocaleTimeString();
  row.append(time, text);
  if (list.id === 'captures') {
    list.append(row);
    if (list.children.length > limit) list.firstElementChild.remove();
  } else {
    list.prepend(row);
    if (list.children.length > limit) list.lastElementChild.remove();
  }
}

onConnect(() => { online = true; status(); });
onDisconnect(() => { online = false; status(); });
onGap(n => logChange('Missed ' + n + ' events'));

on('settings', data => {
  running = data.running;
  status();
  buttons.forEach(b => b.setAttribute('aria-pressed', b.textContent === data.shape));
  for (const key of ['frequency','amplitude']) $(key).value = data[key];
  $('hz').value = data.frequency + ' Hz';
  $('amp').value = data.amplitude + ' V';
});

on('signal', data => {
  const block = new DataView(data);
  for (let i = 0; i < block.byteLength; i += 4) samples.push(block.getFloat32(i, true));
  if (samples.length > 600) samples.splice(0, samples.length - 600);
  $('volts').textContent = samples.at(-1).toFixed(2) + ' V';
  $('peak').textContent = (Math.max(...samples) - Math.min(...samples)).toFixed(2) + ' V';
  draw();
});

on('capture', data => {
  logChange('Capture ' + data.number + ' ' + data.phase, $('captures'), 6);
});

on('activity', data => {
  const {setting, value} = data;
  const labels = {
    running: value ? 'Stream resumed' : 'Stream paused',
    shape: value + ' wave selected',
    frequency: 'Frequency set to ' + value + ' Hz',
    amplitude: 'Amplitude set to ' + value + ' V'
  };
  logChange(labels[setting]);
});

async function update(changes) {
  try { await call('configure', changes); }
  catch (error) { $('note').textContent = error.message; }
}
$('toggle').onclick = () => update({running: !running});
buttons.forEach(b => b.onclick = () => update({shape: b.textContent}));
for (const [key, id, unit] of [['frequency','hz',' Hz'],['amplitude','amp',' V']]) {
  $(key).oninput = () => $(id).value = $(key).value + unit;
  $(key).onchange = () => update({[key]: Number($(key).value)});
}

$('capture').onclick = async () => {
  submitting = true;
  status();
  try {
    // Submit together so ordering comes from the server, not a browser loop.
    await Promise.all([call('capture'), call('capture'), call('capture')]);
  } catch (error) {
    $('note').textContent = error.message;
  } finally {
    submitting = false;
    status();
  }
};
