'use strict';
const $ = id => document.getElementById(id);
let retry = null, busy = false, loginTimer = null, linkRequest = null, selectedChoice = null, lastHistory = null;
async function api(path, options = {}) {
  const response = await fetch(path, options);
  let data = {}; try { data = await response.json(); } catch {}
  if (!response.ok) {
    const failure = new Error(typeof data.detail === 'string' ? data.detail : 'Something went wrong. Please try again.');
    failure.status = response.status;
    throw failure;
  }
  return data;
}
const post = (path, body) => api(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
function error(id, text) { $(id).textContent = text || ''; $(id).hidden = !text; }
function sessionExpired() {
  $('chat').hidden = true; $('logout').hidden = true; $('auth').hidden = false;
  $('link-start').hidden = false; $('link-wait').hidden = true;
  error('auth-error', 'Your session expired. Request a new sign-in link.');
}
function bubble(role, text) {
  const el = document.createElement('div'); el.className = 'bubble ' + role;
  for (const part of text.split(/(https:\/\/[^\s<>]+)/g)) {
    if (part.startsWith('https://')) {
      const link = document.createElement('a'); link.href = part; link.textContent = part;
      link.target = '_blank'; link.rel = 'noopener noreferrer'; el.append(link);
    } else el.append(document.createTextNode(part));
  }
  $('messages').append(el);
}
function replyBubbles(text) {
  const welcome = /^(Hello! I'm FieldOps|¡Hola! Soy FieldOps)/.test(text);
  for (const part of welcome ? text.split('\n\n') : [text]) bubble('assistant', part);
}
function showChoices(choices) {
  $('messages').querySelector('.profile-choices')?.remove();
  if (!choices?.length) return;
  const group = document.createElement('div'); group.className = 'profile-choices';
  for (const choice of choices) {
    const button = document.createElement('button'); button.type = 'button'; button.textContent = choice.title;
    button.addEventListener('click', () => {
      if (busy) return;
      selectedChoice = choice; $('message').value = choice.title; $('composer').requestSubmit();
    });
    group.append(button);
  }
  $('messages').append(group);
}
async function showChat() {
  $('auth').hidden = true; $('chat').hidden = false; $('logout').hidden = false;
  try {
    const data = await api('/api/web/messages');
    if (busy || $('chat').hidden) return;
    const snapshot = JSON.stringify(data);
    if (snapshot === lastHistory) return;
    lastHistory = snapshot;
    $('messages').replaceChildren();
    if (!data.messages.length) $('messages').innerHTML = '<p class="empty">Hello, we are here to support you. Tell us how we can help.</p>';
    for (const item of data.messages) { bubble('user', item.text); replyBubbles(item.reply); }
    showChoices(data.choices);
    $('messages').scrollTop = $('messages').scrollHeight;
  } catch (e) { if (e.status === 401) sessionExpired(); else error('chat-error', e.message); }
}
function clearLink() {
  clearTimeout(loginTimer); loginTimer = null; linkRequest = null;
  sessionStorage.removeItem('fieldops_web_link');
  $('qr-wrap').hidden = true;
  const canvas = $('login-qr');
  canvas.getContext('2d').clearRect(0, 0, canvas.width, canvas.height);
}
function showLink(request) {
  linkRequest = request; $('link-start').hidden = true; $('link-wait').hidden = false;
  $('open-whatsapp').href = request.url; error('auth-error');
  if (Array.isArray(request.qr) && request.qr.length) {
    const canvas = $('login-qr'), scale = 6;
    canvas.width = canvas.height = request.qr.length * scale;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#000';
    request.qr.forEach((row, y) => row.forEach((dark, x) => {
      if (dark) ctx.fillRect(x * scale, y * scale, scale, scale);
    }));
    $('qr-wrap').hidden = false;
  } else $('qr-wrap').hidden = true;
  pollLink();
}
async function pollLink() {
  const current = linkRequest;
  if (!current) return;
  if (Date.now() >= current.expires * 1000) {
    clearLink(); $('link-wait').hidden = true; $('link-start').hidden = false;
    error('auth-error', 'The link expired. Request a new one.'); return;
  }
  try {
    const result = await post('/api/web/link/status', {browser_secret: current.browser_secret});
    if (linkRequest !== current) return;
    if (result.status === 'authenticated') { clearLink(); await showChat(); return; }
    $('login-status').textContent = 'Waiting for authorization…';
  } catch (err) {
    if (linkRequest !== current) return;
    if (err.status === 410) {
      clearLink(); $('link-wait').hidden = true; $('link-start').hidden = false;
      error('auth-error', err.message); return;
    }
    $('login-status').textContent = 'No connection. We will keep trying…';
  }
  loginTimer = setTimeout(pollLink, 3000);
}
$('start-login').addEventListener('click', async () => {
  $('start-login').disabled = true; error('auth-error');
  try {
    const request = await post('/api/web/link', {});
    sessionStorage.setItem('fieldops_web_link', JSON.stringify(request)); showLink(request);
  } catch (err) { error('auth-error', err.message); }
  finally { $('start-login').disabled = false; }
});
$('new-link').addEventListener('click', () => {
  clearLink(); $('link-wait').hidden = true; $('link-start').hidden = false; error('auth-error');
});
$('logout').addEventListener('click', async () => { try { await post('/api/web/logout', {}); location.reload(); } catch(e) { error('chat-error', e.message); } });
$('composer').addEventListener('submit', async e => {
  e.preventDefault(); if (busy) return; const text = $('message').value.trim(); if (!text) return;
  const sentText = selectedChoice && selectedChoice.title === text ? selectedChoice.id : text;
  const item = retry && retry.text === sentText ? retry : {text:sentText, message_id:crypto.randomUUID()};
  busy = true; $('send').disabled = true; error('chat-error');
  try { const data = await post('/api/web/messages', item); lastHistory = null; $('messages').querySelector('.empty')?.remove(); $('messages').querySelector('.profile-choices')?.remove(); bubble('user', text); replyBubbles(data.reply); showChoices(data.choices); $('messages').scrollTop = $('messages').scrollHeight; $('message').value = ''; retry = null; selectedChoice = null; }
  catch(err) { retry = item; if (err.status === 401) sessionExpired(); else error('chat-error', err.message + ' You can resend the same message.'); }
  finally { busy = false; $('send').disabled = false; $('message').focus(); }
});
$('message').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) {e.preventDefault(); $('composer').requestSubmit();} });
document.querySelectorAll('[data-message]').forEach(b => b.addEventListener('click', () => { $('message').value = b.dataset.message; $('composer').requestSubmit(); }));
api('/api/web/session').then(() => { clearLink(); return showChat(); }).catch(() => {
  try {
    const saved = JSON.parse(sessionStorage.getItem('fieldops_web_link'));
    if (saved && Array.isArray(saved.qr)) showLink(saved);
    else if (saved) clearLink();
  }
  catch { clearLink(); }
});

setInterval(() => { if (!$('chat').hidden && !busy && !selectedChoice) showChat(); }, 5000);
