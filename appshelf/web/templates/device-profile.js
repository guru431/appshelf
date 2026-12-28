(function () {
  'use strict';
  var key = 'appshelf-device-profile', profile = null, invite = 'appshelf-device-invite-closed';
  var profiles = [], activeName = '';
  var allowed = ['', 'arm64-v8a', 'arm64-v8a,armeabi-v7a,armeabi', 'armeabi-v7a,armeabi', 'x86_64', 'x86_64,x86', 'x86'];
  function valid(p) {
    return p && (p.sdk === 0 || Number.isInteger(p.sdk) && p.sdk >= 23 && p.sdk <= 36) && allowed.includes(p.abi);
  }
  function load(raw) {
    var saved = JSON.parse(raw);
    profiles = valid(saved) ? [{name: 'Моё устройство', sdk: saved.sdk, abi: saved.abi}] :
      saved && Array.isArray(saved.profiles) ? saved.profiles.filter(function (p) {
        return valid(p) && typeof p.name === 'string' && p.name.length > 0 && p.name.length <= 60;
      }) : [];
    activeName = valid(saved) ? 'Моё устройство' : saved && saved.active || '';
    profile = profiles.find(function (p) { return p.name === activeName && (p.sdk || p.abi); }) || null;
  }
  try { load(localStorage.getItem(key)); } catch (_) {}
  function persist(next, name) {
    var value = JSON.stringify({profiles: next, active: name});
    if (next.length) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
    load(next.length ? value : null);
    fillForms();
    update();
  }
  function assess(v, p) {
    var reasons = [], unknown = [], sdk = Number(v.min), target = Number(v.target), rotation = Number(v.rotation);
    if (!p.sdk) unknown.push('Версия Android не указана');
    else {
      if (!sdk) unknown.push('Минимальная Android неизвестна');
      else if (sdk > p.sdk) reasons.push('Нужна Android с API ' + sdk + '; у устройства API ' + p.sdk);
      // Android installation policy, not the separate Google Play publication requirement:
      // https://developer.android.com/about/versions/15/behavior-changes-all#minimum-target-api-level
      if (!target) unknown.push('targetSdk неизвестен');
      else if (p.sdk >= 35 && target < 24 || p.sdk === 34 && target < 23)
        reasons.push('Слишком старый targetSdk ' + target + ' для обычной установки на выбранную Android');
      if (rotation && p.sdk < rotation) reasons.push('Обновление с сохранением данных при ротации ключа подтверждено только с API ' + rotation);
    }
    if (!p.abi) unknown.push('Архитектура устройства не указана');
    else if (v.abis && !v.abis.split(',').some(function (abi) { return p.abi.split(',').includes(abi); }))
      reasons.push('APK: ' + v.abis + '; устройство: ' + p.abi);
    return {label: reasons.length ? 'Есть ограничения' : unknown.length ? 'Неизвестно' : 'Совместима по известным требованиям',
            reasons: reasons.concat(unknown), limited: reasons.length > 0};
  }
  function fillForms() {
    document.querySelectorAll('[data-device-form]').forEach(function (form) {
      form.elements.sdk.value = profile && profile.sdk || '';
      form.elements.abi.value = profile && profile.abi || '';
      var select = form.elements.profile;
      select.replaceChildren(new Option('Новое устройство', ''));
      profiles.forEach(function (p) { select.add(new Option(p.name, p.name)); });
      select.value = activeName;
      form.elements.profile_name.value = activeName;
    });
  }
  function update() {
    // строка «Устройство: …» Android-страниц; без профиля — приглашение, которое вошедший может скрыть
    document.querySelectorAll('[data-device-line]').forEach(function (line) {
      var form = line.querySelector('[data-device-form]'), text = line.querySelector('[data-device-summary]');
      var dismiss = line.querySelector('[data-device-dismiss]'), closed = false;
      function label(select, value, none) {
        var option = value && Array.from(select.options).find(function (o) { return o.value === String(value); });
        return option ? option.textContent : none;
      }
      text.textContent = profile ? 'Устройство: ' + activeName + ' · Android ' + label(form.elements.sdk, profile.sdk, 'не указан') + ' · ' +
        label(form.elements.abi, profile.abi, 'архитектура не указана') : 'Для какого устройства?';
      text.nextElementSibling.textContent = profile ? 'изменить' : 'указать';
      try { closed = !!localStorage.getItem(invite); } catch (_) {}
      if (dismiss) dismiss.hidden = !!profile;
      line.hidden = !profile && closed && !!dismiss;
    });
    document.querySelectorAll('[data-compatibility]').forEach(function (box) {
      var card = box.closest('.app'), select = card.querySelector('[data-apk-select]');
      var data = select ? select.selectedOptions[0].dataset : box.dataset;
      box.hidden = !profile;
      if (!profile) return;
      var result = assess(data, profile);
      box.querySelector('summary').textContent = result.label;
      box.querySelector('[data-compatibility-reasons]').textContent = result.reasons.join('. ') ||
        'Минимальная Android и архитектура подходят. Дополнительные требования и установленную подпись проверит Android.';
      box.classList.toggle('err', result.limited);
    });
    document.querySelectorAll('[data-fdroid-builds]').forEach(function (select) {
      var hint = select.parentElement.querySelector('[data-build-hint]');
      if (!hint) return;
      var fits = profile && Array.from(select.options).filter(function (o) {
        return !o.disabled && o.dataset.abis !== undefined && !assess(o.dataset, profile).limited;
      }) || [];
      var choice = fits.find(function (o) { return !assess(o.dataset, profile).reasons.length; });
      var defaults = Array.from(select.options).find(function (o) { return !o.disabled; });
      if (!select.dataset.userSelected && !select.hasAttribute('data-exact') && defaults)
        select.selectedIndex = (choice || fits[0] || defaults).index;
      hint.textContent = select.hasAttribute('data-exact') ? select.value ? 'Сборка по ссылке.' : 'Сборка недоступна или неоднозначна. Выберите вручную.' : !profile ? '' : choice ? 'Для профиля подходит: ' + choice.textContent.trim() + '. Выбор можно изменить.' :
        'Подходящая сборка по известным требованиям не найдена. Проверьте архитектуру и Android.';
      if (select.dataset.userSelected) hint.textContent += ' Сохранён ваш выбор.';
      var selected = select.selectedOptions[0];
      if (selected && selected.dataset.abis !== undefined) {
        var result = profile && assess(selected.dataset, profile);
        if (result && (result.limited || result.label === 'Неизвестно')) hint.textContent += ' Выбранная сборка: ' + result.label + '. ' + result.reasons.join('. ');
        hint.textContent += select.hasAttribute('data-history') ?
          ' Источник обновлений сохранится. Для более новой сборки потребуется подтверждение замены.' :
          ' Конкретная сборка не обновляется автоматически.' +
          (select.querySelector('[data-recommended]') ? ' Для автообновлений выберите «Рекомендуемая».' : '');
      }
    });
    document.querySelectorAll('[data-apk-comparison]').forEach(function (box) {
      var selected = Array.from(box.querySelectorAll('select')).map(function (s) { return s.selectedOptions[0]; });
      var fields = ['code', 'date', 'size', 'source', 'signer', 'android', 'abis'];
      box.querySelectorAll('tbody tr').forEach(function (row, index) {
        var values = selected.map(function (option) {
          if (index < fields.length) return option.dataset[fields[index]] || '—';
          if (!profile) return 'Выберите профиль устройства';
          var result = assess(option.dataset, profile);
          return result.label + (result.reasons.length ? ' · ' + result.reasons.join('. ') : '');
        });
        Array.from(row.querySelectorAll('td')).forEach(function (cell, i) { cell.textContent = values[i]; });
        row.classList.toggle('different', values[0] !== values[1]);
      });
    });
  }
  document.querySelectorAll('[data-device-form]').forEach(function (form) {
    var detect = form.querySelector('[data-device-detect]');
    var hints = navigator.userAgentData;
    detect.hidden = !(hints ? hints.platform === 'Android' : /Android/.test(navigator.userAgent));
    detect.addEventListener('click', async function () {
      var values = {};
      if (hints && hints.getHighEntropyValues) {
        try { values = await hints.getHighEntropyValues(['platform','platformVersion','architecture','bitness']); }
        catch (_) {}
      }
      var version = values.platformVersion;
      if (!version && /Firefox\//.test(navigator.userAgent)) {
        var match = navigator.userAgent.match(/Android ([\d.]+)/);
        version = match && match[1];
      }
      var label = /^(7|8)\.1\b/.test(version) ? version.slice(0, 3) : (version || '').split('.')[0];
      var choice = Array.from(form.elements.sdk.options).find(function (o) { return o.text === label; });
      if (choice) form.elements.sdk.value = choice.value;
      var abi = {'arm64':'arm64-v8a', 'arm32':'armeabi-v7a,armeabi', 'x8664':'x86_64', 'x8632':'x86'}[values.architecture + values.bitness];
      if (abi) form.elements.abi.value = abi;
      form.querySelector('[data-device-saved]').textContent = choice ?
        'Проверьте версию и поддержку 32-битных приложений перед сохранением.' : 'Браузер не сообщил версию Android. Выберите её вручную.';
    });
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var next = {sdk: Number(form.elements.sdk.value), abi: form.elements.abi.value};
      if (!valid(next)) return;
      next.name = form.elements.profile_name.value.trim() || activeName || 'Моё устройство';
      try {
        if (profiles.some(function (p) { return p.name !== activeName && p.name.toLowerCase() === next.name.toLowerCase(); })) {
          form.querySelector('[data-device-saved]').textContent = 'Такое имя уже есть. Выберите сохранённое устройство или другое имя.';
          return;
        }
        if (!next.sdk && !next.abi) {
          form.querySelector('[data-device-saved]').textContent = 'Укажите Android или архитектуру устройства.';
          return;
        }
        localStorage.removeItem(invite);
        persist(profiles.filter(function (p) { return p.name !== activeName; }).concat(next), next.name);
        form.querySelector('[data-device-saved]').textContent = 'Профиль сохранён в этом браузере';
      } catch (_) { form.querySelector('[data-device-saved]').textContent = 'Браузер не разрешил сохранить профиль'; }
    });
    form.elements.profile.addEventListener('change', function () {
      persist(profiles, form.elements.profile.value);
    });
    form.querySelector('[data-device-reset]').addEventListener('click', function () {
      try { persist(profiles.filter(function (p) { return p.name !== activeName; }), '');
        form.querySelector('[data-device-saved]').textContent = 'Профиль сброшен';
      } catch (_) { form.querySelector('[data-device-saved]').textContent = 'Браузер не разрешил сбросить профиль'; }
    });
  });
  document.querySelectorAll('[data-device-dismiss]').forEach(function (button) {
    button.addEventListener('click', function () {
      button.closest('[data-device-line]').hidden = true;
      try { localStorage.setItem(invite, '1'); } catch (_) {}
    });
  });
  addEventListener('change', function (event) {
    if (event.target.matches('[data-fdroid-builds]')) event.target.dataset.userSelected = '1';
    if (event.target.matches('[data-apk-select], [data-fdroid-builds], [data-apk-comparison] select')) update();
  });
  addEventListener('storage', function (event) {
    if (event.key !== key) return;
    try { load(event.newValue); } catch (_) { profiles = []; activeName = ''; profile = null; }
    fillForms();
    update();
  });
  var results = document.getElementById('search-results');
  // Поиск вставляет новые строки внутрь списка; подсказки update() меняют только текст и сюда не попадают.
  if (results) new MutationObserver(function (changes) {
    if (changes.some(function (change) {
      return Array.prototype.some.call(change.addedNodes, function (node) {
        return node.nodeType === 1 && (node.matches('[data-fdroid-builds]') || node.querySelector('[data-fdroid-builds]'));
      });
    })) update();
  }).observe(results, {childList: true, subtree: true});
  var effective = document.querySelector('[data-effective-theme]');
  if (effective) {
    var media = matchMedia('(prefers-color-scheme: dark)');
    function theme() { effective.textContent = 'Сейчас в системе: ' + (media.matches ? 'тёмная' : 'светлая'); }
    media.addEventListener('change', theme); theme();
  }
  fillForms();
  update();
})();
