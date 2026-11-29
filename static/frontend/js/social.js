/* =========================================================
   Continue with Google / Apple (login and sign-up pages)
   The provider gives us a signed ID token; Darlova checks it on the server.
   ========================================================= */
$(function () {
  var $box = $('#socialButtons');
  if (!$box.length) return;
  var googleId = $box.data('google'),
    appleId = $box.data('apple'),
    site = $box.data('site') || location.origin,
    params = new URLSearchParams(location.search);

  function loadScript(src) {
    return new Promise(function (ok, fail) {
      if (document.querySelector('script[src="' + src + '"]')) return ok();
      var s = document.createElement('script');
      s.src = src;
      s.async = true;
      s.onload = ok;
      s.onerror = fail;
      document.head.appendChild(s);
    });
  }
  function sendToken(provider, token, name) {
    $box.find('.social-btn').prop('disabled', true);
    $.ajax({
      url: '/auth/social/' + provider + '/' + (params.get('next') ? '?next=' + encodeURIComponent(params.get('next')) : ''),
      method: 'POST',
      contentType: 'application/json',
      data: JSON.stringify({ token: token, name: name || '' }),
      headers: { 'X-CSRFToken': $('meta[name="csrf-token"]').attr('content') },
    })
      .done(function (r) { location.href = r.redirect; })
      .fail(function (xhr) {
        showToast((xhr.responseJSON && xhr.responseJSON.error) || 'Sign-in failed. Please try again.', 'exclamation-circle-fill');
        $box.find('.social-btn').prop('disabled', false);
      });
  }

  /* Google: Google Identity Services gives an ID token ("credential") */
  if (googleId) {
    loadScript('https://accounts.google.com/gsi/client').then(function () {
      google.accounts.id.initialize({
        client_id: googleId,
        callback: function (res) { sendToken('google', res.credential); },
        ux_mode: 'popup',
        auto_select: false,
      });
      // Google's own button (hidden) does the sign-in; our styled button clicks it.
      google.accounts.id.renderButton(document.getElementById('googleBtnHost'), { type: 'standard', width: 300 });
    });
    $box.on('click', '[data-social="google"]', function () {
      var real = document.querySelector('#googleBtnHost div[role="button"]');
      if (real) real.click();
      else if (window.google) google.accounts.id.prompt();
      else showToast('Google sign-in is still loading. Try again in a second.', 'hourglass-split');
    });
  }

  /* Apple: Sign in with Apple JS (popup) */
  if (appleId) {
    var appleReady = loadScript('https://appleid.cdn-apple.com/appleauth/static/jsapi/appleid/1/en_US/appleid.auth.js').then(function () {
      AppleID.auth.init({ clientId: appleId, scope: 'name email', redirectURI: site + '/auth/apple/callback/', usePopup: true });
    });
    $box.on('click', '[data-social="apple"]', function () {
      appleReady.then(function () { return AppleID.auth.signIn(); }).then(function (res) {
        var u = res.user && res.user.name ? res.user.name.firstName : '';
        sendToken('apple', res.authorization.id_token, u);
      }).catch(function (e) {
        if (e && e.error === 'popup_closed_by_user') return;
        showToast('Apple sign-in was cancelled or failed.', 'exclamation-circle-fill');
      });
    });
  }
});
