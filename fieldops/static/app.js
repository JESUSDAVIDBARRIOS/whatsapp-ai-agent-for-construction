'use strict';
const $ = (id) => document.getElementById(id);
const people = [...document.querySelectorAll('.person')];
const histories = new Map();
let selected = people[0];
let busy = false;
let retry = null;

function render() {
  $('identity').textContent = selected.querySelector('strong').textContent;
  $('number').textContent = 'Shared demo profile';
  $('messages').replaceChildren();
  const history = histories.get(selected.dataset.profile) || [];
  if (!history.length) {
    const el = document.createElement('p');
    el.className = 'empty';
    const title = document.createElement('span');
    title.textContent = 'Hello, we are here to support you.';
    el.append(title, document.createTextNode('Start with Hello or ask about your project’s tasks.'));
    $('messages').append(el);
  }
  for (const item of history) {
    const el = document.createElement('div');
    el.className = `bubble ${item.role === 'user' ? 'user' : ''}`;
    for (const part of item.text.split(/(https:\/\/[^\s<>]+)/g)) {
      if (part.startsWith('https://')) {
        const link = document.createElement('a'); link.href = part; link.textContent = part;
        link.target = '_blank'; link.rel = 'noopener noreferrer'; el.append(link);
      } else el.append(document.createTextNode(part));
    }
    const time = document.createElement('small');
    time.textContent = item.time;
    el.append(time);
    $('messages').append(el);
  }
  $('messages').scrollTop = $('messages').scrollHeight;
}

async function initialize() {
  try {
    const response = await fetch('/api/demo/session');
    if (!response.ok) throw new Error();
    await response.json();
    const configResponse = await fetch('/api/demo/config');
    if (!configResponse.ok) throw new Error();
    const config = await configResponse.json();
    $('provider').textContent = config.provider === 'demo' ? '· demo without AI' : `· ${config.provider}`;
    await loadHistory(selected);
  } catch { $('provider').textContent = '· check connection'; }
}

async function loadHistory(person) {
  const response = await fetch(`/api/demo/messages?profile=${encodeURIComponent(person.dataset.profile)}`);
  if (!response.ok) throw new Error('Could not load this demo profile.');
  const data = await response.json();
  const history = [];
  for (const item of data.messages) {
    const at = new Date(item.time).getTime();
    const time = new Date(at).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
    history.push({role: 'user', text: item.text, time, at});
    const parts = /^(Hello! I'm FieldOps|¡Hola! Soy FieldOps)/.test(item.reply) ? item.reply.split('\n\n') : [item.reply];
    for (const part of parts) history.push({role: 'assistant', text: part, time, at});
  }
  for (const item of data.notifications || []) {
    const at = new Date(item.time).getTime();
    history.push({
      role: 'assistant', text: item.text, at,
      time: new Date(at).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}),
    });
  }
  history.sort((a, b) => a.at - b.at);
  histories.set(person.dataset.profile, history);
  if (selected === person) render();
}

people.forEach((person) => person.addEventListener('click', async () => {
  people.forEach((p) => { p.classList.remove('selected'); p.setAttribute('aria-pressed', 'false'); });
  selected = person;
  person.classList.add('selected');
  person.setAttribute('aria-pressed', 'true');
  $('error').hidden = true;
  try {
    await loadHistory(person);
  } catch (error) {
    $('error').textContent = error.message || 'Could not load this profile.';
    $('error').hidden = false;
  }
}));

$('composer').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (busy) return;
  const text = $('message').value.trim();
  if (!text) return;
  const profile = selected.dataset.profile;
  // Reuse the message ID after an uncertain network result, avoiding duplicate writes.
  const message = retry && retry.profile === profile && retry.text === text ? retry : {profile, text, message_id: crypto.randomUUID()};
  busy = true;
  $('send').disabled = true;
  $('send').textContent = 'Sending…';
  $('error').hidden = true;
  try {
    const response = await fetch('/api/demo/messages', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(message)});
    if (!response.ok) throw new Error('Could not send. Try again with the same message.');
    const data = await response.json();
    const history = histories.get(profile) || [];
    const time = new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
    history.push({role: 'user', text, time});
    const parts = /^(Hello! I'm FieldOps|¡Hola! Soy FieldOps)/.test(data.reply) ? data.reply.split('\n\n') : [data.reply];
    for (const part of parts) history.push({role: 'assistant', text: part, time});
    histories.set(profile, history);
    retry = null;
    $('message').value = '';
    if (selected.dataset.profile === profile) render();
  } catch (error) {
    retry = message;
    $('error').textContent = error.message || 'Connection error. Please try again.';
    $('error').hidden = false;
  } finally {
    busy = false;
    $('send').disabled = false;
    $('send').textContent = 'Send ↗';
    $('message').focus();
  }
});

$('message').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); $('composer').requestSubmit(); }
});
document.querySelectorAll('[data-message]').forEach((button) => button.addEventListener('click', () => {
  $('message').value = button.dataset.message;
  $('composer').requestSubmit();
}));
render();
initialize();
