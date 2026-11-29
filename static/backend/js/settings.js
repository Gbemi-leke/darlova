/* =========================================================
   settings.html — every control saves to your account
   ========================================================= */
$(function () {
  /* scrollspy-style highlight */
  var $links = $('#setNav .nav-link');
  $(window).on('scroll', function () {
    var y = $(window).scrollTop() + 140,
      cur = 'account';
    $('section[id]').each(function () {
      if ($(this).offset().top <= y) cur = this.id;
    });
    $links.removeClass('active').filter('[href="#' + cur + '"]').addClass('active');
  });

  /* reduce motion (this device only) */
  try {
    if (localStorage.getItem('lv-rm') === '1') {
      $('#reduceMotion').prop('checked', true);
      $('body').addClass('rm');
    }
  } catch (e) {}
  $('<style>.rm *{animation:none!important;transition:none!important}</style>').appendTo('head');
  $('#reduceMotion').on('change', function () {
    $('body').toggleClass('rm', this.checked);
    try {
      localStorage.setItem('lv-rm', this.checked ? '1' : '0');
    } catch (e) {}
    showToast(this.checked ? 'Animations reduced' : 'Animations on', 'magic');
  });

  /* account */
  $('#accForm').on('submit', function (e) {
    e.preventDefault();
    var $b = $(this).find('button').prop('disabled', true);
    api('POST', '/api/settings/account/', { email: $('#sEmail').val(), phone: $('#sPhone').val(), city: $('#sCity').val() })
      .done(function () { showToast('Account details saved', 'check-circle-fill'); })
      .always(function () { $b.prop('disabled', false); });
  });

  /* switches save instantly */
  $('.sw[data-pref]').on('change', function () {
    var el = this,
      data = {};
    data[$(el).data('pref')] = el.checked;
    api('POST', '/api/settings/prefs/', data)
      .done(function () {
        showToast('Saved', 'check-circle-fill');
        if ($(el).data('pref') === 'is_visible') $('#pauseBtn').text(el.checked ? 'Pause instead' : 'Profile paused · Resume');
      })
      .fail(function () { el.checked = !el.checked; });
  });

  /* age range */
  $('#dMin,#dMax')
    .on('input', function () {
      var a = +$('#dMin').val(),
        b = +$('#dMax').val();
      if (a > b) {
        if (this.id === 'dMin') $('#dMax').val(a);
        else $('#dMin').val(b);
      }
      $('#dAgeOut').text($('#dMin').val() + ' – ' + $('#dMax').val());
    })
    .on('change', function () {
      api('POST', '/api/settings/prefs/', { age_min: +$('#dMin').val(), age_max: +$('#dMax').val() }).done(function () {
        showToast('Age range saved', 'check-circle-fill');
      });
    });

  /* who you want to see */
  $('#dShow').on('click', '[data-show]', function () {
    var $b = $(this);
    if ($b.hasClass('active')) return;
    api('POST', '/api/settings/prefs/', { show_me: $b.data('show') }).done(function () {
      $('#dShow [data-show]').removeClass('active').attr('aria-checked', 'false');
      $b.addClass('active').attr('aria-checked', 'true');
      showToast('You\'ll now see ' + $b.text().toLowerCase(), 'check-circle-fill');
    });
  });

  $('#incog').on('change', function () {
    if (this.checked) {
      this.checked = false;
      showToast('Incognito is a Premium feature', 'gem');
    }
  });

  /* password */
  $('#pwForm').on('submit', function (e) {
    e.preventDefault();
    var f = this;
    if (f.new.value.length < 8) return showToast('New password needs 8+ characters', 'exclamation-circle-fill');
    var $b = $(f).find('button').prop('disabled', true);
    api('POST', '/api/settings/password/', { current: f.current ? f.current.value : '', new: f.new.value })
      .done(function () {
        f.reset();
        $('#pwBox').collapse('hide');
        showToast('Password saved', 'key-fill');
        if (!f.current) setTimeout(function () { location.reload(); }, 900);
      })
      .always(function () { $b.prop('disabled', false); });
  });
  $('#signoutOthers').on('click', function () {
    api('POST', '/api/settings/signout-others/').done(function (r) {
      showToast(r.removed ? 'Logged out of ' + r.removed + ' other device' + (r.removed > 1 ? 's' : '') : 'No other devices were logged in', 'shield-check');
    });
  });

  /* blocked members */
  $('#blockedList').on('click', '.unblock', function () {
    var $row = $(this).closest('[data-user]');
    api('POST', '/api/unblock/', { user_id: $row.data('user') }).done(function () {
      $row.remove();
      var n = $('#blockedList [data-user]').length;
      $('#blockedCount').text(n ? n + ' blocked' : 'No one blocked');
      showToast('Unblocked', 'check-circle-fill');
      if (!n) bootstrap.Modal.getInstance('#blockedModal').hide();
    });
  });

  /* phone notifications (Web Push) */
  var pushTexts = {
    on: 'On for this device. You\'ll get alerts for messages, matches and news.',
    off: 'Get alerts for messages, matches and news, even when Darlova is closed.',
    denied: 'Blocked. Allow notifications for Darlova in your phone or browser settings.',
    'needs-install': 'On iPhone: add Darlova to your home screen, then turn this on from the app.',
    unsupported: "This browser can't show notifications.",
  };
  function pushUI(state) {
    $('#pushStatus').text(pushTexts[state] || pushTexts.off);
    $('#pushTest').prop('hidden', state !== 'on');
    $('#pushBtn').text(state === 'on' ? 'Turn off' : state === 'needs-install' ? 'How?' : 'Turn on')
      .toggleClass('btn-brand', state !== 'on').toggleClass('btn-glass', state === 'on')
      .data('state', state).prop('disabled', state === 'unsupported');
  }
  if (window.DarlovaPush) DarlovaPush.status().then(pushUI);
  $('#pushBtn').on('click', function () {
    var state = $(this).data('state');
    if (state === 'needs-install') return window.showInstallHelp && showInstallHelp(true);
    var $b = $(this).prop('disabled', true);
    (state === 'on' ? DarlovaPush.disable() : DarlovaPush.enable())
      .then(function () {
        showToast(state === 'on' ? 'Notifications turned off' : 'Notifications are on', state === 'on' ? 'bell-slash' : 'bell-fill');
      })
      .catch(function (r) { DarlovaPush.explain(r); })
      .then(function () { return DarlovaPush.status(); })
      .then(function (st) { pushUI(st); $b.prop('disabled', st === 'unsupported'); });
  });
  $('#pushTest').on('click', function () {
    DarlovaPush.test().done(function () { showToast('Test sent. Check your notifications.', 'send-fill'); });
  });

  /* 2-step login */
  var method = null;
  $('#twofaPick').on('click', '[data-method]', function () {
    method = $(this).data('method');
    api('POST', '/api/2fa/start/', { method: method }).done(function (r) {
      $('#twofaPick').prop('hidden', true);
      $('#twofaSetup').prop('hidden', false);
      if (method === 'app') {
        $('#twofaQr').html('<div class="qr-box">' + r.qr + '</div><div class="small mt-2 text-muted-2">Can\'t scan? Enter this key:<br><code>' +
          esc(r.secret.replace(/(.{4})/g, '$1 ').trim()) + '</code></div>');
        $('#twofaHelp').text('Scan with your authenticator app, then enter the 6-digit code it shows.');
      } else {
        $('#twofaQr').html('<i class="bi bi-envelope-check fs-1 text-brand"></i>');
        $('#twofaHelp').text('We emailed a 6-digit code to ' + r.sentTo + '. Enter it below.');
      }
      $('#twofaCode').val('').trigger('focus');
    });
  });
  $('#twofaConfirm').on('click', function () {
    api('POST', '/api/2fa/confirm/', { method: method, code: $('#twofaCode').val() }).done(function (r) {
      $('#twofaSetup').prop('hidden', true);
      $('#twofaDone').prop('hidden', false);
      $('#twofaCodesList').text(r.backupCodes.join('\n'));
    });
  });
  $('#twofaCode').on('keydown', function (e) { if (e.key === 'Enter') $('#twofaConfirm').trigger('click'); });
  $('#copyCodes').on('click', function () {
    if (navigator.clipboard) navigator.clipboard.writeText($('#twofaCodesList').text());
    showToast('Backup codes copied', 'clipboard-check');
  });
  function askPassword(label) {
    return prompt(label);
  }
  $('#twofaOff').on('click', function () {
    var pw = askPassword('Enter your password to turn off 2-step login:');
    if (pw === null) return;
    api('POST', '/api/2fa/disable/', { password: pw }).done(function () {
      showToast('2-step login turned off', 'shield');
      setTimeout(function () { location.reload(); }, 800);
    });
  });
  $('#twofaCodes').on('click', function () {
    var pw = askPassword('Enter your password to make new backup codes (the old ones stop working):');
    if (pw === null) return;
    api('POST', '/api/2fa/backup-codes/', { password: pw }).done(function (r) {
      $('#twofaPick, #twofaSetup').prop('hidden', true);
      $('#twofaDone').prop('hidden', false).find('p').first().html('<i class="bi bi-check-circle-fill text-success me-1"></i> New backup codes');
      $('#twofaCodesList').text(r.backupCodes.join('\n'));
      bootstrap.Modal.getOrCreateInstance('#twofaModal').show();
    });
  });

  /* connected accounts */
  $(document).on('click', '.unlink', function () {
    var prov = $(this).data('provider');
    if (!confirm('Disconnect ' + prov + '?')) return;
    api('POST', '/api/social/unlink/', { provider: prov }).done(function () { location.reload(); });
  });

  /* camera and microphone */
  function mediaText(state) {
    $('#mediaStatus').text({
      granted: 'Allowed. You can make voice and video calls.',
      denied: 'Blocked. Allow camera and microphone for Darlova in your phone or browser settings.',
      prompt: 'Darlova will ask the first time you call.',
    }[state] || 'Needed for voice and video calls.');
  }
  if (navigator.permissions && navigator.permissions.query) {
    navigator.permissions.query({ name: 'microphone' }).then(function (p) { mediaText(p.state); p.onchange = function () { mediaText(p.state); }; }).catch(function () {});
  }
  $('#mediaBtn').on('click', function () {
    if (!navigator.mediaDevices) return showToast("This browser can't make calls.", 'exclamation-circle-fill');
    navigator.mediaDevices.getUserMedia({ audio: true, video: true }).then(function (s) {
      s.getTracks().forEach(function (t) { t.stop(); });
      mediaText('granted');
      showToast('Camera and microphone are working', 'camera-video-fill');
    }).catch(function () { mediaText('denied'); });
  });

  /* pause / delete */
  $('#pauseBtn').on('click', function () {
    var $sw = $('.sw[data-pref="is_visible"]');
    $sw.prop('checked', !$sw.prop('checked')).trigger('change');
  });
  $('#delInput').on('input', function () {
    $('#delBtn').prop('disabled', this.value !== 'DELETE');
  });
  $('#delBtn').on('click', function () {
    var $b = $(this).prop('disabled', true);
    api('POST', '/api/settings/delete/', { confirm: $('#delInput').val(), password: $('#delPass').val() })
      .done(function () {
        bootstrap.Modal.getInstance('#delModal').hide();
        showToast('Your account has been deleted', 'trash');
        setTimeout(function () { location.href = '/'; }, 1300);
      })
      .fail(function () { $b.prop('disabled', false); });
  });
});
