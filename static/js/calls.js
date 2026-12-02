/* =========================================================
   Voice & video calls (WebRTC)
   - Audio/video goes directly between the two phones (or through
     a TURN relay if their networks need it).
   - The server only passes the connection details ("offer", "answer",
     network candidates), checked every second during a call.
   - Incoming calls ring on any dashboard page.
   ========================================================= */
(function () {
  var RING_POLL = 2500, CALL_POLL = 1000, CONNECT_TIMEOUT = 25000;
  var pc = null, local = null, call = null, pollTimer = null, ringTimer = null,
    lastSignal = 0, startedAt = null, clock = null, iceServers = null, pendingCandidates = [], outbox = [], facing = 'user', connectTimer = null, reconnecting = false,
    declined = {};

  function csrf() { return $('meta[name="csrf-token"]').attr('content'); }
  function post(url, data) {
    return $.ajax({ url: url, method: 'POST', contentType: 'application/json', data: JSON.stringify(data || {}),
      headers: { 'X-CSRFToken': csrf() }, dataType: 'json' });
  }
  function config() {
    if (iceServers) return $.Deferred().resolve(iceServers).promise();
    return $.getJSON('/api/calls/config/').then(function (r) { iceServers = r.iceServers; return iceServers; });
  }
  function media(video) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia)
      return Promise.reject(new Error('Calls need a newer browser (or the Darlova app on your home screen).'));
    return navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true },
      video: video ? { facingMode: facing, width: { ideal: 1280 }, height: { ideal: 720 } } : false,
    }).catch(function (e) {
      throw new Error(e && e.name === 'NotAllowedError'
        ? 'Allow ' + (video ? 'camera and microphone' : 'microphone') + ' access for Darlova to make calls.'
        : 'Could not use your ' + (video ? 'camera/microphone' : 'microphone') + '.');
    });
  }

  /* ---------------- the call screen ---------------- */
  function ui() {
    if ($('#callScreen').length) return $('#callScreen');
    return $(
      '<div class="call-screen" id="callScreen" hidden role="dialog" aria-label="Call">' +
        '<video id="remoteVideo" autoplay playsinline muted></video>' +
        '<audio id="remoteAudio" autoplay playsinline></audio>' +
        '<button type="button" class="call-tap" id="callTap" hidden><i class="bi bi-volume-up-fill"></i> Tap to hear</button>' +
        '<div class="call-who"><img id="callAvatar" class="call-avatar" alt=""><div class="call-name" id="callName"></div>' +
        '<div class="call-state" id="callState"></div></div>' +
        '<video id="localVideo" autoplay playsinline muted></video>' +
        '<div class="call-controls">' +
          '<button type="button" class="cc" id="ccMute" aria-label="Mute"><i class="bi bi-mic-fill"></i></button>' +
          '<button type="button" class="cc" id="ccSpeaker" aria-label="Speaker" hidden><i class="bi bi-volume-up-fill"></i></button>' +
          '<button type="button" class="cc" id="ccCam" aria-label="Camera off"><i class="bi bi-camera-video-fill"></i></button>' +
          '<button type="button" class="cc" id="ccFlip" aria-label="Switch camera"><i class="bi bi-arrow-repeat"></i></button>' +
          '<button type="button" class="cc end" id="ccEnd" aria-label="End call"><i class="bi bi-telephone-x-fill"></i></button>' +
        '</div>' +
        '<div class="call-controls incoming">' +
          '<button type="button" class="cc end" id="ccDecline" aria-label="Decline"><i class="bi bi-telephone-x-fill"></i></button>' +
          '<button type="button" class="cc accept" id="ccAccept" aria-label="Answer"><i class="bi bi-telephone-fill"></i></button>' +
        '</div>' +
      '</div>',
    ).appendTo('body');
  }
  function show(c, state, incoming) {
    var $s = ui();
    $s.prop('hidden', false).toggleClass('video', !!c.video).toggleClass('ringing-in', !!incoming).removeClass('connected');
    $('#callAvatar').attr('src', c.user.img);
    $('#callName').text(c.user.name);
    $('#callState').text(state);
    $('#ccCam, #ccFlip').toggle(!!c.video);
    $('body').addClass('in-call');
  }
  function setState(t) { $('#callState').text(t); }
  function hide() {
    $('#callScreen').prop('hidden', true).removeClass('connected ringing-in');
    $('body').removeClass('in-call');
  }

  /* ---------------- ringing sounds ----------------
     Phones only let a page play sound after the member has tapped something, so the
     two tones are "unlocked" on the first tap anywhere in the app. After that an
     incoming call can ring by itself. */
  var tones = {};
  function tone(kind) {
    if (tones[kind]) return tones[kind];
    var src = document.body.getAttribute(kind === 'in' ? 'data-ring' : 'data-ringback');
    if (!src) return null;
    var a = new Audio(src);
    a.loop = true; a.preload = 'auto'; a.setAttribute('playsinline', '');
    return (tones[kind] = a);
  }
  function unlockTones() {
    ['in', 'out'].forEach(function (k) {
      var a = tone(k);
      if (!a || a._unlocked) return;
      a.muted = true;
      var p = a.play();
      if (p && p.then) p.then(function () {
        if (a._ringing) { a.muted = false; return; }   // a call started while unlocking
        a.pause(); a.currentTime = 0; a.muted = false; a._unlocked = true;
      }).catch(function () {});
    });
  }
  ['pointerdown', 'touchend', 'keydown'].forEach(function (ev) {
    document.addEventListener(ev, unlockTones, { capture: true, passive: true });
  });
  function ring(on, kind) {
    clearInterval(ringTimer);
    ['in', 'out'].forEach(function (k) {
      var a = tones[k];
      if (a) { a._ringing = false; a.pause(); try { a.currentTime = 0; } catch (e) {} }
    });
    if (navigator.vibrate) navigator.vibrate(0);
    if (!on) return;
    var a = tone(kind);
    if (a) {
      a._ringing = true; a.muted = false;
      var p = a.play();
      if (p && p.catch) p.catch(function () {});  // not unlocked yet: the call screen still shows
    }
    if (kind === 'in' && navigator.vibrate) {
      navigator.vibrate([400, 200, 400]);
      ringTimer = setInterval(function () { navigator.vibrate([400, 200, 400]); }, 3000);
    }
  }

  /* ---------------- WebRTC ---------------- */
  function peer(servers) {
    pc = new RTCPeerConnection({ iceServers: servers });
    local.getTracks().forEach(function (t) { pc.addTrack(t, local); });
    pc.onicecandidate = function (e) {
      if (!e.candidate || !call) return;
      // The caller's first candidates can appear before the server has given the call an id: keep them until then.
      if (call.id) post('/api/calls/' + call.id + '/signal/', { candidate: e.candidate.toJSON() });
      else outbox.push(e.candidate.toJSON());
    };
    pc.ontrack = function (e) {
      var stream = e.streams[0] || new MediaStream([e.track]);
      // Sound plays through the <audio> element (the video element stays muted, so there's no echo).
      var v = $('#remoteVideo')[0], a = $('#remoteAudio')[0];
      if (v.srcObject !== stream) { v.srcObject = stream; v.play().catch(function () {}); }
      if (a.srcObject !== stream) { a.srcObject = stream; playAudio(); }
    };
    // connectionState is missing on some older iPhones, so watch the ICE state too.
    pc.onconnectionstatechange = pc.oniceconnectionstatechange = function () {
      if (!pc) return;
      var st = pc.connectionState || pc.iceConnectionState;
      if (st === 'connected' || pc.iceConnectionState === 'connected' || pc.iceConnectionState === 'completed') connected();
      else if (st === 'disconnected' && startedAt) { reconnecting = true; setState('Reconnecting…'); }
      else if (st === 'failed') failed();
    };
  }
  function playAudio() {
    var a = $('#remoteAudio')[0];
    if (!a || !a.srcObject) return;
    a.muted = false;
    var p = a.play();
    if (p && p.catch) p.then(function () { $('#callTap').prop('hidden', true); })
      .catch(function () { $('#callTap').prop('hidden', false); }); // the phone blocked sound until a tap
  }
  /* ---------------- speaker / earpiece ----------------
     Websites can only pick the sound output where the browser allows it (Chrome on Android and computers).
     Elsewhere (iPhone) the button stays hidden and the phone decides. */
  var outputs = [], outIdx = 0;
  function isSpeaker(d) { return /speaker/i.test(d.label) && !/head|ear|bluetooth/i.test(d.label); }
  function findOutputs() {
    var a = $('#remoteAudio')[0];
    if (!a || typeof a.setSinkId !== 'function' || !navigator.mediaDevices.enumerateDevices) return;
    navigator.mediaDevices.enumerateDevices().then(function (list) {
      outputs = list.filter(function (d) { return d.kind === 'audiooutput' && d.deviceId !== 'communications'; });
      if (outputs.length < 2) { $('#ccSpeaker').prop('hidden', true); return; }
      // voice calls start on the earpiece, video calls on the speaker (like a normal phone call)
      var want = call && call.video;
      var i = outputs.findIndex(function (d) { return want ? isSpeaker(d) : !isSpeaker(d) && d.deviceId !== 'default'; });
      useOutput(i > -1 ? i : 0, true);
      $('#ccSpeaker').prop('hidden', false);
    }).catch(function () {});
  }
  function useOutput(i, quiet) {
    var d = outputs[i], a = $('#remoteAudio')[0];
    if (!d || !a) return;
    a.setSinkId(d.deviceId).then(function () {
      outIdx = i;
      var spk = isSpeaker(d);
      // same icon as a normal phone: the speaker button turns white when the speaker is on
      $('#ccSpeaker').toggleClass('on', spk).attr('aria-label', spk ? 'Speaker on' : 'Speaker off');
      if (!quiet) showToast(spk ? 'Speaker on' : (d.label || 'Sound output changed'), spk ? 'volume-up' : 'telephone');
    }).catch(function () { if (!quiet) showToast("Couldn't switch the sound", 'volume-mute'); });
  }
  function toggleSpeaker() {
    if (outputs.length < 2) return;
    var cur = outputs[outIdx];
    // speaker <-> earpiece if both exist; otherwise go through the list (headphones, speakers…)
    var next = outputs.findIndex(function (d) { return isSpeaker(cur) ? !isSpeaker(d) && d.deviceId !== 'default' : isSpeaker(d); });
    useOutput(next > -1 && next !== outIdx ? next : (outIdx + 1) % outputs.length);
  }

  function failed() {
    if (!call) return;
    setState("Couldn't connect the call. Check your internet and try again.");
    setTimeout(function () { hangUp(true); }, 3000);
  }
  function waitForConnection() {
    clearTimeout(connectTimer);
    connectTimer = setTimeout(function () { if (call && !startedAt) failed(); }, CONNECT_TIMEOUT);
  }
  function connected() {
    clearTimeout(connectTimer);
    reconnecting = false;
    if (clock) return;
    ring(false);
    playAudio();
    $('#callScreen').addClass('connected');
    startedAt = startedAt || Date.now();
    clearInterval(clock);
    clock = setInterval(function () {
      var s = Math.round((Date.now() - startedAt) / 1000);
      if (!reconnecting) setState(Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2));
    }, 1000);
  }
  function addCandidates(list) {
    list.forEach(function (c) {
      lastSignal = Math.max(lastSignal, c.id);
      if (pc && pc.remoteDescription) pc.addIceCandidate(c.candidate).catch(function () {});
      else pendingCandidates.push(c.candidate);
    });
  }
  function flushCandidates() {
    pendingCandidates.splice(0).forEach(function (c) { pc.addIceCandidate(c).catch(function () {}); });
  }
  function poll() {
    if (!call) return;
    $.getJSON('/api/calls/' + call.id + '/', { after: lastSignal }).done(function (r) {
      if (!call) return;
      if (r.answer && pc && !pc.remoteDescription) {
        pc.setRemoteDescription({ type: 'answer', sdp: r.answer }).then(flushCandidates);
        setState('Connecting…');
        ring(false);
        waitForConnection();
      }
      addCandidates(r.candidates || []);
      // still ringing on their side: ask for another alert every few seconds (that's the "ring" on a closed phone)
      if (r.status === 'ringing' && call.outgoing && Date.now() - (call.lastRing || 0) > 4000) {
        call.lastRing = Date.now();
        post('/api/calls/' + call.id + '/ring/', {});
      }
      if (['declined', 'missed', 'ended', 'cancelled'].indexOf(r.status) > -1) {
        setState({ declined: 'Call declined', missed: 'No answer', ended: 'Call ended', cancelled: 'Call ended' }[r.status]);
        cleanup(1500);
      }
    }).fail(function (xhr) { if (xhr.status === 400 || xhr.status === 404) cleanup(0); });
  }

  /* ---------------- outgoing ---------------- */
  function start(matchId, video, user) {
    if (call) return showToast("You're already on a call", 'telephone');
    call = { id: null, video: video, user: user };
    show(call, 'Starting…', false);
    $.when(config()).then(function (servers) {
      return media(video).then(function (stream) {
        local = stream;
        $('#localVideo')[0].srcObject = stream;
        findOutputs();
        peer(servers);
        return pc.createOffer();
      });
    }).then(function (offer) {
      return pc.setLocalDescription(offer).then(function () {
        return post('/api/calls/start/', { match_id: matchId, video: video, sdp: offer.sdp });
      });
    }).then(function (r) {
      call = r.call;
      call.outgoing = true; call.lastRing = Date.now();
      outbox.splice(0).forEach(function (c) { post('/api/calls/' + call.id + '/signal/', { candidate: c }); });
      setState('Ringing…');
      ring(true, 'out');
      pollTimer = setInterval(poll, CALL_POLL);
    }).catch(function (e) {
      var msg = (e && e.responseJSON && e.responseJSON.error) || (e && e.message) || 'Could not start the call.';
      showToast(msg, 'exclamation-circle-fill');
      cleanup(0);
    });
  }

  /* ---------------- incoming ---------------- */
  var incoming = null;
  function checkIncoming() {
    if (call) return;
    $.getJSON('/api/calls/incoming/').done(function (r) {
      if (!r.call || call || declined[r.call.id]) return;
      incoming = r.call;
      call = r.call;
      show(r.call, (r.call.video ? 'Video' : 'Voice') + ' call…', true);
      ring(true, 'in');
      pollTimer = setInterval(poll, CALL_POLL * 2); // notices if the caller hangs up
    });
  }
  function accept() {
    var c = incoming;
    if (!c) return;
    closeCallAlert(c.id);
    ring(false);
    // Unlock sound now, while we still have the tap (some phones block audio started later).
    try { var a = $('#remoteAudio')[0]; a.muted = true; a.play().catch(function () {}); } catch (e) {}
    $('#callScreen').removeClass('ringing-in');
    setState('Connecting…');
    clearInterval(pollTimer);
    $.when(config()).then(function (servers) {
      return media(c.video).then(function (stream) {
        local = stream;
        $('#localVideo')[0].srcObject = stream;
        findOutputs();
        peer(servers);
        return pc.setRemoteDescription({ type: 'offer', sdp: c.offer });
      });
    }).then(function () {
      flushCandidates();
      return pc.createAnswer();
    }).then(function (answer) {
      return pc.setLocalDescription(answer).then(function () {
        return post('/api/calls/' + c.id + '/answer/', { sdp: answer.sdp });
      });
    }).then(function () {
      pollTimer = setInterval(poll, CALL_POLL);
      waitForConnection();
      poll();
    }).catch(function (e) {
      var msg = (e && e.responseJSON && e.responseJSON.error) || (e && e.message) || 'Could not answer.';
      showToast(msg, 'exclamation-circle-fill');
      hangUp(true);
    });
  }
  function decline() {
    if (!incoming) return;
    declined[incoming.id] = true;
    post('/api/calls/' + incoming.id + '/decline/');
    cleanup(0);
  }

  /* ---------------- hang up / clean up ---------------- */
  function hangUp(silent) {
    if (call && call.id) post('/api/calls/' + call.id + '/end/');
    if (!silent) setState('Call ended');
    cleanup(silent ? 0 : 800);
  }
  function closeCallAlert(id) {
    if (!id || !navigator.serviceWorker || !navigator.serviceWorker.getRegistration) return;
    navigator.serviceWorker.getRegistration().then(function (reg) {
      if (reg && typeof reg.getNotifications === 'function') reg.getNotifications().then(function (list) {
        list.forEach(function (n) { if (n.tag && n.tag.indexOf('call-' + id + '-') === 0) n.close(); });
      });
    }).catch(function () {});
  }
  function cleanup(delay) {
    if (call) closeCallAlert(call.id);
    ring(false);
    clearInterval(pollTimer);
    clearInterval(clock); clock = null;
    clearTimeout(connectTimer);
    $('#callTap').prop('hidden', true);
    $('#ccSpeaker').prop('hidden', true).removeClass('on'); outputs = []; outIdx = 0;
    if (pc) { try { pc.close(); } catch (e) {} pc = null; }
    if (local) { local.getTracks().forEach(function (t) { t.stop(); }); local = null; }
    var ended = call;
    call = incoming = null;
    lastSignal = 0; startedAt = null; pendingCandidates = []; outbox = [];
    setTimeout(function () {
      if (!call) hide();
      $('#remoteVideo, #localVideo, #remoteAudio').each(function () { this.srcObject = null; });
    }, delay || 0);
    if (ended && location.pathname === '/messages/') setTimeout(function () { $(document).trigger('call-ended'); }, 600);
  }

  /* ---------------- controls ---------------- */
  $(document).on('click', '#ccEnd', function () { hangUp(false); });
  $(document).on('click', '#callTap', playAudio);
  $(document).on('click', '#ccSpeaker', toggleSpeaker);
  $(document).on('click', '#ccAccept', accept);
  $(document).on('click', '#ccDecline', decline);
  $(document).on('click', '#ccMute', function () {
    if (!local) return;
    var t = local.getAudioTracks()[0];
    t.enabled = !t.enabled;
    $(this).toggleClass('off', !t.enabled).find('i').attr('class', 'bi bi-' + (t.enabled ? 'mic-fill' : 'mic-mute-fill'));
  });
  $(document).on('click', '#ccCam', function () {
    if (!local || !local.getVideoTracks()[0]) return;
    var t = local.getVideoTracks()[0];
    t.enabled = !t.enabled;
    $(this).toggleClass('off', !t.enabled).find('i').attr('class', 'bi bi-' + (t.enabled ? 'camera-video-fill' : 'camera-video-off-fill'));
  });
  $(document).on('click', '#ccFlip', function () {
    if (!local || !pc) return;
    facing = facing === 'user' ? 'environment' : 'user';
    navigator.mediaDevices.getUserMedia({ video: { facingMode: facing } }).then(function (s) {
      var nt = s.getVideoTracks()[0], sender = pc.getSenders().find(function (x) { return x.track && x.track.kind === 'video'; });
      if (sender) sender.replaceTrack(nt);
      local.getVideoTracks().forEach(function (t) { t.stop(); local.removeTrack(t); });
      local.addTrack(nt);
      $('#localVideo')[0].srcObject = local;
    }).catch(function () { showToast("Couldn't switch camera", 'camera-video-off'); });
  });
  window.addEventListener('beforeunload', function () {
    if (call && call.id) fetch('/api/calls/' + call.id + '/end/', { method: 'POST', keepalive: true, headers: { 'X-CSRFToken': csrf() } });
  });

  window.DarlovaCall = { start: start, hangUp: hangUp };

  $(function () {
    if (!$('body').hasClass('app-shell') || !window.RTCPeerConnection) return;
    checkIncoming();
    setInterval(checkIncoming, RING_POLL);
    // A call push arrived: ring straight away.
    if (navigator.serviceWorker) navigator.serviceWorker.addEventListener('message', function (e) {
      if (e.data && e.data.type === 'incoming-call') checkIncoming();
    });
    document.addEventListener('visibilitychange', function () { if (!document.hidden) checkIncoming(); });
  });
})();
