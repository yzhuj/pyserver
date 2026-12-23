import {call, on, onConnect, onDisconnect} from '/PyServer.js';

const button = document.querySelector('#add');
const result = document.querySelector('#result');
const count = document.querySelector('#count');
const log = document.querySelector('#log');

button.onclick = async () => {
  result.textContent = await call('increment');
};

onConnect(() => button.disabled = false);
onDisconnect(() => button.disabled = true);

on('count', value => {
  count.textContent = value;
});

on('log', value => {
  const item = document.createElement('li');
  item.textContent = value;
  log.append(item);
});
