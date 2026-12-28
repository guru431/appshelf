/* Resumable APK uploads. Shared page/service-worker code; deliberately no fetch interception or page cache. */
(function (root) {
  'use strict';
  var worker = typeof document === 'undefined';
  if (!root.indexedDB || !root.crypto || !root.crypto.subtle) return;
  var currentUser = worker ? 0 : Number(document.currentScript.dataset.uploadUser || 0);
  if (!worker && !currentUser) return;
  if (!worker) root.ApkUploads = {};
  var opened, registration, tray;
  var running = new Map(), controllers = new Map(), localFiles = new Map(), views = new Map(), intents = new Map();
  var trayItems = new Map(), pendingRows = new Map();
  function warn(event) {
    event.preventDefault(); event.returnValue = '';
  }
  function guard() {
    if (worker) return;
    if (Array.from(localFiles.keys()).some(function (key) { return running.has(key); })) addEventListener('beforeunload', warn);
    else removeEventListener('beforeunload', warn);
  }
  function random() { return Array.from(crypto.getRandomValues(new Uint8Array(16)), function (n) { return n.toString(16).padStart(2, '0'); }).join(''); }
  function open() {
    if (!opened) opened = new Promise(function (resolve, reject) {
      var request = indexedDB.open('appshelf-apk-uploads', 1);
      request.onupgradeneeded = function () { request.result.createObjectStore('uploads', {keyPath: 'key'}); };
      request.onsuccess = function () { resolve(request.result); };
      request.onerror = function () { reject(request.error); };
    }).catch(function (error) { opened = null; throw error; });
    return opened;
  }
  async function read(key) {
    var db = await open();
    return new Promise(function (resolve, reject) {
      var store = db.transaction('uploads').objectStore('uploads');
      var request = key === undefined ? store.getAll() : store.get(key);
      request.onsuccess = function () { resolve(request.result); };
      request.onerror = function () { reject(request.error); };
    });
  }
  async function edit(key, change) {
    var db = await open();
    return new Promise(function (resolve, reject) {
      var tx = db.transaction('uploads', 'readwrite'), store = tx.objectStore('uploads'), value, failure;
      var request = store.get(key);
      request.onsuccess = function () {
        try {
          value = change(request.result);
          if (value === null) store.delete(key);
          else if (value !== undefined) store.put(value);
        } catch (error) { failure = error; tx.abort(); }
      };
      tx.oncomplete = function () { resolve(value); };
      tx.onabort = tx.onerror = function () { reject(failure || tx.error || new Error('Не удалось сохранить состояние загрузки')); };
    });
  }
  function size(bytes) {
    if (bytes < 1048576) return Math.ceil(bytes / 1024) + ' КБ';
    return (bytes / 1048576).toLocaleString('ru-RU', {maximumFractionDigits: 1}) + ' МБ';
  }
  async function digest(raw) {
    return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', raw)), function (n) { return n.toString(16).padStart(2, '0'); }).join('');
  }
  async function fingerprint(file) {
    var first = new Uint8Array(await file.slice(0, 65536).arrayBuffer());
    var last = new Uint8Array(await file.slice(Math.max(0, file.size - 65536)).arrayBuffer());
    var length = new TextEncoder().encode(String(file.size)), sample = new Uint8Array(first.length + last.length + length.length);
    sample.set(first); sample.set(last, first.length); sample.set(length, first.length + last.length);
    return digest(sample);
  }
  function url(record, suffix) {
    var target = new URL(record.endpoint, root.location.origin);
    if (target.origin !== root.location.origin || !/^\/android\/(?:public\/)?uploads$/.test(target.pathname)
        || target.searchParams.get('person') !== String(record.owner)) throw new Error('Неверная полка загрузки');
    target.pathname += suffix || ''; return target.href;
  }
  async function notify(key) {
    try {
      if (worker) {
        var clients = await root.clients.matchAll({type: 'window', includeUncontrolled: true});
        clients.forEach(function (client) { client.postMessage({type: 'apk-upload-update', key: key}); });
      } else await refresh(key);
    } catch (error) { /* A closed page must not interrupt the transfer. */ }
  }
  async function update(key, values) {
    var result = await edit(key, function (record) {
      if (!record) return record;
      var next = Object.assign({}, values);
      if (record.state === 'paused' && !next.state) delete next.message;
      Object.assign(record, next, {updated: Date.now()}); return record;
    });
    await notify(key); return result;
  }
  async function problem(response) {
    // Текст отказа: JSON приложения или короткий text/plain проверки входа и полки (403, 409).
    var type = response.headers.get('content-type') || '';
    if (type.includes('application/json')) {
      var value = await response.json().catch(function () { return {}; });
      return value.error || (typeof value.detail === 'string' ? value.detail : '');
    }
    return type.startsWith('text/plain') && response.status !== 401 ? (await response.text()).trim().slice(0, 300) : '';
  }
  async function request(record, suffix, options) {
    var abort = new AbortController(), key = record.key;
    if (!controllers.has(key)) controllers.set(key, new Set());
    var group = controllers.get(key); group.add(abort);
    var timer = setTimeout(function () { abort.abort(); }, 90000);
    try {
      var response = await fetch(url(record, suffix), Object.assign({cache: 'no-store', credentials: 'same-origin', signal: abort.signal}, options));
      if (response.ok && (response.headers.get('content-type') || '').includes('application/json')) return await response.json();
      var error = new Error((!response.ok && await problem(response)) || (response.status === 401 || response.ok ? 'Войдите снова, чтобы продолжить загрузку' : 'Сервер не принял часть файла (HTTP ' + response.status + ')'));
      error.status = response.ok ? 401 : response.status; throw error;
    } finally { clearTimeout(timer); group.delete(abort); }
  }
  function abort(key) { if (controllers.has(key)) controllers.get(key).forEach(function (control) { control.abort(); }); }
  function retryPause(key, delay) {
    var control = new AbortController(), group = controllers.get(key);
    group.add(control);
    return new Promise(function (resolve) {
      function finish() { clearTimeout(timer); group.delete(control); resolve(); }
      var timer = setTimeout(finish, delay);
      control.signal.addEventListener('abort', finish, {once:true});
    });
  }
  async function execute(key, supplied) {
    var token = random();
    var record = await edit(key, function (r) {
      if (!r || ['paused', 'done', 'error'].includes(r.state) || r.leaseUntil > Date.now()) return;
      if (r.state === 'waiting' && r.nextRetryAt > Date.now()) return;
      r.state = 'uploading'; r.message = ''; r.speed = 0;
      r.lease = token; r.leaseUntil = Date.now() + 20000; return r;
    });
    if (!record) return;
    await notify(key);
    var heartbeat = setInterval(function () {
      edit(key, function (r) { if (r && r.lease === token) r.leaseUntil = Date.now() + 20000; return r; }).catch(function () {});
    }, 5000);
    try {
      var file = supplied || record.blob, state, create = {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({client_id: record.clientId,
          size: record.size, filename: record.filename, name: record.name, fingerprint: record.fingerprint, package: record.package})
      };
      state = await request(record, record.session ? '/' + record.session : '', record.session ? {} : create);
      // Номер загрузки — до проверки паузы: без него отмена не найдёт загрузку на сервере.
      record = await update(key, {session: state.id, expiresAt: state.expires_at, message: 'Проверяем сохранённые части…'});
      if (!record || record.state === 'paused') return;
      if (state.fingerprint !== record.fingerprint || state.size !== record.size) throw new Error('Выбран другой файл');
      if (!state.job_id) {
        if (!file) { await update(key, {state: 'paused', message: 'Выберите тот же файл, чтобы продолжить с сохранённого места'}); return; }
        var count = Math.ceil(file.size / state.chunk_size), done = Object.assign({}, state.parts), queue = [];
        function length(index) { return Math.min(state.chunk_size, file.size - index * state.chunk_size); }
        function confirmed() { return Object.keys(done).reduce(function (total, index) { return total + length(Number(index)); }, 0); }
        for (var index = 0; index < count; index++) {
          if (done[index]) {
            var saved = await file.slice(index * state.chunk_size, (index + 1) * state.chunk_size).arrayBuffer();
            if (await digest(saved) !== done[index]) {
              var mismatch = new Error('Файл отличается. Для докачки выберите исходный APK; для другого файла начните новую передачу');
              mismatch.status = 409; throw mismatch;
            }
          } else queue.push(index);
        }
        var initial = confirmed(), started = performance.now();
        await update(key, {loaded: initial, message: ''});
        var failure;
        function stop(error) {
          if (!failure) { failure = error; abort(key); }
        }
        async function send() {
          while (queue.length) {
            var number = queue.shift();
            var current = await read(key);
            if (failure || !current || current.state === 'paused' || current.lease !== token) return;
            var raw = await file.slice(number * state.chunk_size, (number + 1) * state.chunk_size).arrayBuffer();
            var hash = await digest(raw);
            for (var attempt = 0; ; attempt++) {
              current = await read(key);
              if (failure || !current || current.state === 'paused' || current.lease !== token) return;
              try {
                var accepted = await request(record, '/' + state.id + '/parts/' + number, {method: 'POST',
                  headers: {'Content-Type': 'application/octet-stream', 'X-Chunk-SHA256': hash}, body: raw});
                done[number] = hash;
                var loaded = confirmed(), elapsed = (performance.now() - started) / 1000;
                await update(key, {loaded: loaded, expiresAt: accepted.expires_at,
                  speed: elapsed > 0 ? (loaded - initial) / elapsed : 0, message: ''});
                break;
              } catch (error) {
                current = await read(key);
                if (failure || !current || current.state === 'paused' || current.lease !== token) return;
                if (error.status === 507 || attempt >= 4 || error.status && error.status < 500 && error.status !== 408) throw error;
                await update(key, {message: 'Связь прервалась. Повторяем только недоставленную часть…'});
                if (!failure) await retryPause(key, Math.min(15000, 1000 * Math.pow(2, attempt)));
              }
            }
          }
        }
        await Promise.all([send().catch(stop), send().catch(stop)]);
        if (failure) throw failure;
        var current = await read(key);
        if (!current || current.state === 'paused' || current.lease !== token) return;
        if (confirmed() !== file.size) throw new Error('Список полученных частей не совпал с размером файла. Нажмите «Продолжить», чтобы проверить части снова');
        await update(key, {message: 'Файл передан. Собираем части на сервере…'});
        state = await request(record, '/' + state.id + '/finish', {method: 'POST'});
      }
      localFiles.delete(key); guard();
      await update(key, {state: 'done', loaded: record.size, blob: null, jobId: state.job_id, message: 'Файл передан на обработку'});
    } catch (error) {
      var latest = await read(key);
      var message = error.name === 'TypeError' || error.name === 'AbortError' ?
        'Связь прервалась. Полученные части сохранены; продолжим после восстановления сети' : error.message;
      if (latest && ((latest.session && error.status === 404) || error.status === 410)) {
        await update(key, {session: null, clientId: random(), loaded: 0, expiresAt: null, state: 'paused', message: message +
          '. Нажмите «Продолжить», чтобы начать новую передачу'});
        return;
      }
      var delay = error.status === 507 ? Math.min(300000, (latest && latest.retryDelay || 5000) * 2) : 0;
      if (latest && latest.lease === token && !['paused', 'done'].includes(latest.state)) await update(key, {
        state: error.status && error.status < 500 ? 'error' : 'waiting', retryDelay: delay,
        nextRetryAt: delay ? Date.now() + delay : 0,
        message: message || 'Связь прервалась. Полученные части остаются на сервере'});
    } finally {
      clearInterval(heartbeat); controllers.delete(key);
      await edit(key, function (r) { if (r && r.lease === token) { r.leaseUntil = 0; r.lease = ''; } return r; });
      await notify(key);
    }
  }
  function run(key, file) {
    if (running.has(key)) return running.get(key).then(async function () {
      var record = await read(key);
      // Быстрое «Продолжить» ждёт завершения своей задачи. Чужую аренду перепроверит restore().
      if (record && record.state === 'uploading' && !(record.leaseUntil > Date.now())) return run(key, file);
    });
    var task = execute(key, file).finally(function () { running.delete(key); guard(); });
    running.set(key, task); guard(); return task;
  }
  async function pause(key, message) {
    await edit(key, function (r) {
      if (r && r.state !== 'done') { r.state = 'paused'; r.message = message || 'На паузе. Полученные части сохранены'; r.updated = Date.now(); }
      return r;
    });
    abort(key); await notify(key);
  }
  async function cancelRemote(record) {
    if (!record.session) {
      // Ответ на создание мог не дойти: сервер найдёт загрузку по client_id.
      return request(record, '/cancel', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({client_id: record.clientId})});
    }
    try { return await request(record, '/' + record.session + '/cancel', {method: 'POST'}); }
    catch (error) {
      if (error.status !== 409) throw error;
      var state = await request(record, '/' + record.session);
      if (!state.job_id) throw error;
      return state;
    }
  }
  async function cancel(key) {
    await pause(key);
    var record = await read(key);
    if (!record || record.state === 'done') return;
    try { var result = await cancelRemote(record); }
    catch (error) {
      if (!record.session || (error.status !== 404 && error.status !== 410))
        return pause(key, 'Не удалось отменить передачу. ' + (error.status ? error.message : 'Нет связи с сервером.') +
          ' Передача на паузе. Повторите отмену позже.');
    }
    if (result && result.job_id) {
      await update(key, {state: 'done', loaded: record.size, blob: null, jobId: result.job_id, message: 'Файл передан на обработку'});
      localFiles.delete(key); return;
    }
    await edit(key, function () { return null; }); localFiles.delete(key); await notify(key);
  }
  if (worker) {
    root.addEventListener('install', function (event) { event.waitUntil(root.skipWaiting()); });
    root.addEventListener('activate', function (event) { event.waitUntil(root.clients.claim()); });
    root.addEventListener('message', function (event) {
      var data = event.data || {};
      if (!event.source || new URL(event.source.url).origin !== root.location.origin) return;
      if (data.type === 'apk-upload-forget') { abort(data.key); return; }
      if (!['apk-upload', 'apk-upload-pause', 'apk-upload-resume', 'apk-upload-cancel'].includes(data.type)) return;
      var previous = intents.get(data.key) || Promise.resolve();
      var transition = previous.catch(function () {}).then(async function () {
        if (data.type === 'apk-upload-pause') await pause(data.key);
        if (data.type === 'apk-upload-resume') await update(data.key, {state: 'uploading', message: 'Продолжаем с сохранённого места…'});
        if (data.type === 'apk-upload-cancel') await cancel(data.key);
      });
      intents.set(data.key, transition);
      event.waitUntil(transition.then(function () {
        if (data.type === 'apk-upload' || data.type === 'apk-upload-resume') return run(data.key);
      }));
    });
    root.addEventListener('sync', function (event) {
      if (event.tag === 'apk-upload') event.waitUntil(read().then(function (records) {
        return Promise.all(records.filter(function (r) { return r.blob && ['uploading', 'waiting'].includes(r.state); }).map(async function (r) {
          await run(r.key);
          var latest = await read(r.key);
          if (latest && latest.state === 'waiting') throw new Error('Retry APK transfer when connectivity returns');
        }));
      }));
    });
    return;
  }
  async function service() {
    if (!navigator.serviceWorker) return null;
    if (!registration) registration = navigator.serviceWorker.register('/pwa/upload-worker.js', {scope: '/'}).then(function () {
      return navigator.serviceWorker.ready;
    }).catch(function () { return null; });
    return registration;
  }
  async function workerHandle() {
    if (!navigator.serviceWorker) return null;
    return navigator.serviceWorker.controller || (await service())?.active;
  }
  async function kick(key) {
    var record = await read(key);
    if (!record || ['done', 'paused', 'error'].includes(record.state)) return;
    var handle = record.blob && await workerHandle();
    if (handle) {
      var reg = await service();
      handle.postMessage({type: 'apk-upload', key: key});
      if (reg && reg.sync) reg.sync.register('apk-upload').catch(function () {});
    } else run(key, localFiles.get(key)).catch(function () {});
  }
  async function resume(key) {
    await update(key, {state: 'uploading', message: 'Продолжаем с сохранённого места…'}); await kick(key);
  }
  function controls(box, key, record) {
    box.querySelector('[data-upload-pause]').onclick = async function () {
      var handle = record.blob && await workerHandle();
      var action = record.state === 'uploading' ? 'pause' : 'resume';
      if (record.blob && handle) { handle.postMessage({type: 'apk-upload-' + action, key: key}); return; }
      (action === 'pause' ? pause(key) : resume(key)).catch(function (error) {
        box.querySelector('[data-upload-status]').textContent = error.message;
      });
    };
    box.querySelector('[data-upload-cancel]').onclick = async function () {
      try {
        var handle = record.blob && await workerHandle();
        if (record.blob && handle) { handle.postMessage({type: 'apk-upload-cancel', key: key}); return; }
        this.disabled = true;
        try { await cancel(key); } finally { this.disabled = false; }
      } catch (error) { box.querySelector('[data-upload-status]').textContent = error.status ? error.message : 'Нет связи с сервером. Передача на паузе; отмену можно повторить после восстановления сети.'; }
    };
  }
  function display(box, record) {
    box.hidden = false;
    var bar = box.querySelector('[data-upload-progress]'), status = box.querySelector('[data-upload-status]');
    var percent = Math.min(100, Math.floor((record.loaded || 0) / record.size * 100));
    bar.value = percent;
    var text = percent + ' % · ' + size(record.loaded || 0) + ' из ' + size(record.size);
    if (record.speed > 0 && record.state === 'uploading') text += ' · ' + size(record.speed) + '/с';
    status.textContent = (record.state === 'done' ? 'Файл передан на обработку' : record.message || 'Отправляем APK') + ' · ' + text;
    status.className = record.state === 'error' ? 'meta err' : 'meta';
    box.querySelector('[data-upload-controls]').hidden = record.state === 'done';
    var hint = box.querySelector('[data-upload-background]'); hint.hidden = record.state === 'done';
    hint.textContent = record.blob ? 'Отправляем частями. Если Android усыпит браузер, продолжим при возвращении. Прогресс хранится 7 дней.' :
      'Файл не сохранён в браузере. После закрытия страницы выберите тот же APK — продолжим с сохранённой части.';
    box.querySelector('[data-upload-pause]').textContent = record.state === 'uploading' ? 'Пауза' : 'Продолжить';
    box.querySelector('[data-upload-pause]').disabled = record.state === 'paused' && record.leaseUntil > Date.now();
  }
  async function refresh(key) {
    var record = await read(key), view = views.get(key);
    if (view) {
      var form = view.form, box = form.querySelector('[data-upload-feedback]');
      if (!record) {
        box.hidden = true; view.inputs.forEach(function (input) { input.element.disabled = input.disabled; });
        view.button.disabled = false; view.button.textContent = view.label; form.removeAttribute('aria-busy'); views.delete(key); return;
      }
      display(box, record); controls(box, key, record);
      var busy = record.state === 'uploading' || record.leaseUntil > Date.now();
      view.inputs.forEach(function (input) { input.element.disabled = busy || input.disabled; });
      view.button.disabled = busy; view.button.textContent = busy ? 'Загрузка…' : view.label;
      if (busy) form.setAttribute('aria-busy', 'true'); else form.removeAttribute('aria-busy');
      if (record.state === 'done') {
        if (!view.navigating) { view.navigating = true; location.assign(form.dataset.uploadTarget); }
        return;
      }
    }
    await renderTray();
  }
  async function renderTray() {
    // Завершённая на глазах передача остаётся строкой со ссылкой: задание и карточка видны только после обновления.
    var records = (await read()).filter(function (r) {
      return r.owner === currentUser && !views.has(r.key) && (r.state !== 'done' || trayItems.has(r.key));
    });
    if (!tray && records.length) {
      tray = document.createElement('section'); tray.className = 'card'; tray.dataset.uploadTray = ''; tray.setAttribute('aria-label', 'Загрузки APK');
      document.querySelector('main').prepend(tray);
    }
    if (!tray) return;
    // Узлы живут, пока жива передача: кнопки не пересоздаются на каждую часть и нажатие не теряется.
    var keys = new Set(records.map(function (r) { return r.key; }));
    trayItems.forEach(function (item, key) {
      if (!keys.has(key)) { item.title.remove(); item.box.remove(); item.link.remove(); trayItems.delete(key); }
    });
    tray.hidden = !records.length;
    records.forEach(function (record) {
      var item = trayItems.get(record.key);
      if (!item) {
        item = {title: document.createElement('b'), box: document.createElement('div'), link: document.createElement('a')};
        item.box.className = 'upload-feedback';
        item.box.innerHTML = '<div class="meta" data-destination></div><progress data-upload-progress max="100" aria-label="Отправка APK на сервер"></progress>' +
          '<p data-upload-status role="status" aria-live="polite" aria-atomic="true"></p>' +
          '<div class="upload-controls" data-upload-controls><button type="button" class="secondary sm" data-upload-pause></button>' +
          '<button type="button" class="secondary sm" data-upload-cancel>Отменить</button></div>' +
          '<p class="hint" data-upload-background>Полученные части хранятся 7 дней. После возвращения продолжим отправку.</p>';
        item.link.textContent = 'Выбрать тот же файл для продолжения';
        tray.append(item.title, item.box, item.link); trayItems.set(record.key, item);
      }
      item.title.textContent = record.filename;
      item.box.querySelector('[data-destination]').textContent = uploadDestination(record.target === '/android/public',
        record.package) + (record.expiresAt ? ' · части до ' + transferTime(record.expiresAt) : '') +
        (record.blob ? ' · APK сохранён в браузере' : localFiles.has(record.key) ?
          ' · APK открыт в этой вкладке' : ' · потребуется снова выбрать файл');
      var focused = item.box.contains(document.activeElement);
      display(item.box, record); controls(item.box, record.key, record);
      var destination = record.filename + ' · ' + item.box.querySelector('[data-destination]').textContent;
      item.box.querySelectorAll('button').forEach(function (b) { b.setAttribute('aria-label', b.textContent + ' · ' + destination); });
      item.link.setAttribute('aria-description', destination);
      if (record.state === 'done') {
        item.link.textContent = location.pathname === record.target ? 'Обновить страницу' : 'Открыть полку';
        item.link.href = record.target + '?person=' + currentUser; item.link.hidden = false;
        if (focused) item.link.focus();   // «Пауза» и «Отменить» скрыты — фокус не должен упасть на body
        return;
      }
      // Новая версия карточки продолжается только из её формы: каталог с открытым диалогом источника.
      item.link.textContent = 'Выбрать тот же файл для продолжения';
      item.link.href = resumeUrl(record.target, record.package);
      item.link.hidden = !!(record.blob || localFiles.has(record.key));
    });
  }
  function resumeUrl(target, packageName) {
    var person = '?person=' + currentUser;
    return packageName ? target + person + '#source-' + encodeURIComponent(packageName)
      : target + '/add' + person + '#add-file';
  }
  function transferTime(value) { return value.slice(0, 16).replace('T', ' ') + ' UTC'; }
  function uploadDestination(isPublic, packageName) {
    return (isPublic ? 'Публичная полка' : 'Личная полка') + ' · ' + (packageName || 'новое приложение');
  }
  async function renderPending() {
    // «Добавить»: загрузки на сервере, которых нет в лотке этого браузера (другое устройство, очищенные данные).
    var section = document.querySelector('[data-pending-uploads]'), list = section && section.querySelector('[data-pending-list]');
    if (!list) return;
    var failure = section.querySelector('[data-pending-error]'), items;
    try {
      var response = await fetch(section.dataset.uploadApi, {cache: 'no-store', credentials: 'same-origin'});
      if (!response.ok) throw new Error('pending uploads unavailable');
      var value = await response.json();
      if (!value || !Array.isArray(value.uploads) || !value.uploads.every(function (item) {
        return item && typeof item.id === 'string' && typeof item.filename === 'string' &&
          typeof item.updated_at === 'string' && Number.isFinite(item.received) && Number.isFinite(item.size);
      })) throw new Error('invalid pending uploads');
      var local = new Set((await read().catch(function () { return []; })).filter(function (r) {
        return r.owner === currentUser && r.state !== 'done';
      }).map(function (r) { return r.session; }));
      items = value.uploads.filter(function (item) { return !local.has(item.id); });
    } catch (error) {
      failure.hidden = false; section.hidden = false; return;
    }
    failure.hidden = true;
    var ids = new Set(items.map(function (item) { return item.id; }));
    pendingRows.forEach(function (row, id) { if (!ids.has(id)) { row.remove(); pendingRows.delete(id); } });
    items.forEach(function (item) {
      var progress = size(item.received) + ' из ' + size(item.size) + (item.mine ? '' : ' · ' + item.person) +
        ' · ' + uploadDestination(item.public, item.package) + ' · ' + transferTime(item.updated_at) +
        (item.expires_at ? ' · части до ' + transferTime(item.expires_at) : '');
      var existing = pendingRows.get(item.id);
      if (existing) {
        var line = existing.querySelector('[data-pending-progress]');
        line.textContent = progress;
        return;
      }
      var row = document.createElement('div'), body = document.createElement('div'), title = document.createElement('b');
      var meta = document.createElement('div'), error = document.createElement('div');
      var button = document.createElement('button');
      row.className = 'row'; body.className = 'body'; meta.className = 'meta';
      title.textContent = item.filename;
      meta.textContent = progress; meta.setAttribute('data-pending-progress', '');
      error.className = 'meta err';
      button.type = 'button'; button.className = 'secondary sm'; button.textContent = 'Отменить';
      button.setAttribute('aria-label', 'Отменить загрузку ' + item.filename);
      button.onclick = async function () {
        button.disabled = true;
        try {
          var target = new URL(section.dataset.uploadApi, location.origin);
          target.pathname += '/' + item.id + '/cancel';
          var result = await fetch(target, {method: 'POST', cache: 'no-store', credentials: 'same-origin'});
          if (result.ok || result.status === 404 || result.status === 410) {
            row.remove(); pendingRows.delete(item.id); section.hidden = !pendingRows.size; return;
          }
          error.textContent = await problem(result) || 'Не удалось отменить загрузку (HTTP ' + result.status + ')';
        } catch (_) { error.textContent = 'Нет связи с сервером. Повторите отмену позже'; }
        button.disabled = false;
      };
      body.append(title, meta);
      if (item.mine) {
        var resume = document.createElement('a');
        resume.textContent = 'Выбрать тот же файл и продолжить';
        resume.href = resumeUrl(item.public ? '/android/public' : '/android', item.package);
        body.append(resume);
      }
      body.append(error); row.append(body, button); list.append(row); pendingRows.set(item.id, row);
    });
    section.hidden = !pendingRows.size;
  }
  function revealPicker() {
    var chosen;
    try { chosen = document.getElementById(decodeURIComponent(location.hash.slice(1))); } catch (_) { return; }
    if (!chosen) return;
    if (location.hash === '#add-file') {
      if (chosen.hidden) document.querySelector('[data-add-seg] a[href="#add-file"]').click();
    } else if (location.hash.startsWith('#source-') && chosen.tagName === 'DIALOG') {
      if (!chosen.open) chosen.showModal();
    } else return;
    var file = chosen.querySelector('input[type=file]');
    if (file) file.focus();
  }
  window.addEventListener('hashchange', revealPicker);
  document.addEventListener('click', function (event) {
    var link = event.target.closest('a');
    if (link && link.href === location.href) setTimeout(revealPicker, 0);
  });
  revealPicker();
  document.querySelectorAll('form[data-apk-upload]').forEach(function (form) {
    form.addEventListener('submit', async function (event) {
      event.preventDefault(); if (form.getAttribute('aria-busy') === 'true') return;
      var file = form.elements.file.files[0], box = form.querySelector('[data-upload-feedback]');
      if (!file) { form.reportValidity(); return; }
      var button = form.querySelector('button'), label = button.textContent;
      var inputs = Array.from(form.querySelectorAll('input')).map(function (input) { return {element: input, disabled: input.disabled}; });
      form.setAttribute('aria-busy', 'true'); button.disabled = true;
      inputs.forEach(function (input) { input.element.disabled = true; });
      views.forEach(function (view, oldKey) { if (view.form === form) views.delete(oldKey); });
      box.hidden = false; box.querySelector('[data-upload-status]').textContent = 'Готовим файл для докачки…';
      box.querySelector('[data-upload-progress]').removeAttribute('value');
      box.querySelector('[data-upload-controls]').hidden = true;
      box.scrollIntoView({block: 'nearest'});
      var storageFailed = false;
      try {
        if (!file.size || file.size > 1073741824) throw new Error('Выберите непустой APK до 1 ГБ');
        var api = new URL(form.dataset.uploadApi, location.origin); api.searchParams.set('person', currentUser);
        var hash = await fingerprint(file), packageName = form.dataset.uploadPackage || '';
        var key = currentUser + ':' + api.pathname + ':' + packageName + ':' + hash;
        var record;
        try { record = await read(key); }
        catch (error) { storageFailed = true; throw error; }
        if (!record || record.state === 'done') record = {key: key, clientId: random(), owner: currentUser,
          endpoint: api.pathname + api.search, package: packageName, target: new URL(form.dataset.uploadTarget, location.origin).pathname,
          size: file.size, fingerprint: hash, filename: file.name, name: form.elements.name ? form.elements.name.value : '', loaded: 0};
        record.blob = file; record.state = 'uploading'; record.message = ''; record.updated = Date.now();
        try { await edit(key, function () { return record; }); }
        catch (error) {
          record.blob = null;
          try { await edit(key, function () { return record; }); }
          catch (failure) { storageFailed = true; throw failure; }
          localFiles.set(key, file);
        }
        var dialog = form.closest('dialog');
        function detach() {
          views.delete(key); form.removeAttribute('aria-busy'); box.hidden = true;
          inputs.forEach(function (input) { input.element.disabled = input.disabled; });
          button.disabled = false; button.textContent = label;
          renderTray().catch(function () {});
        }
        views.set(key, {form: form, button: button, label: label, inputs: inputs});
        if (dialog && !dialog.open) detach();
        else if (dialog) dialog.addEventListener('close', detach, {once:true});
        await refresh(key); await kick(key);
      } catch (error) {
        form.removeAttribute('aria-busy'); button.disabled = false;
        inputs.forEach(function (input) { input.element.disabled = input.disabled; });
        if (storageFailed) {
          if (root.ApkUploads.multipart) root.ApkUploads.multipart(form);
          else HTMLFormElement.prototype.submit.call(form);
          return;
        }
        box.querySelector('[data-upload-status]').textContent = error.message || 'Не удалось подготовить докачку. Попробуйте другой браузер';
        await renderTray().catch(function () {});
      }
    });
  });
  if (navigator.serviceWorker) navigator.serviceWorker.addEventListener('message', function (event) {
    if (event.data && event.data.type === 'apk-upload-update') refresh(event.data.key).catch(function () {});
  });
  async function forget(owner) {
    var records = await read();
    var handle;
    try {
      if (navigator.serviceWorker) handle = navigator.serviceWorker.controller || (await navigator.serviceWorker.getRegistration())?.active;
    } catch (_) {}  // Keep clearing local records if workers are disabled.
    await Promise.all(records.filter(function (r) { return !owner || r.owner === owner; }).map(async function (r) {
      abort(r.key); localFiles.delete(r.key); views.delete(r.key);
      try { if (handle) handle.postMessage({type:'apk-upload-forget', key:r.key}); } catch (_) {}
      await edit(r.key, function () { return null; });
    }));
    guard();
  }
  document.addEventListener('submit', function (event) {
    var form = event.target, path = new URL(form.action).pathname;
    var match = path.match(/^\/logout(?:-all)?(?:\/(\d+))?$/) || path.match(/^\/admin\/users\/(\d+)\/logout-all$/);
    if (!match || event.defaultPrevented) return;
    event.preventDefault();
    Promise.race([forget(Number(match[1])), new Promise(function (resolve) { setTimeout(resolve, 1500); })])
      .catch(function () {}).then(function () { HTMLFormElement.prototype.submit.call(form); });
  });
  async function restore() {
    var records = await read();
    await renderTray();
    for (var record of records) {
      if (record.state === 'done' || Date.now() - record.updated > 7 * 86400000) {
        await edit(record.key, function (r) { if (r && r.updated === record.updated && r.state === record.state) return null; });
        continue;
      }
      if (record.owner === currentUser && navigator.onLine !== false && !(record.leaseUntil > Date.now()) &&
          !(record.state === 'waiting' && record.nextRetryAt > Date.now()) && ['uploading', 'waiting'].includes(record.state)) await kick(record.key);
    }
    await renderTray();
  }
  addEventListener('online', function () { restore().catch(function () {}); });
  addEventListener('pageshow', function () { restore().catch(function () {}); });
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { restore().catch(function () {}); renderPending().catch(function () {}); }
  });
  setInterval(function () { if (!document.hidden) restore().catch(function () {}); }, 10000);
  restore().catch(function () {});
  var retryPending = document.querySelector('[data-pending-retry]');
  if (retryPending) retryPending.onclick = renderPending;
  renderPending().catch(function () {});
})(globalThis);
