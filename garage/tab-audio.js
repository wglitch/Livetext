function initTabAudio() {
  const section = document.querySelector('#tab-audio');
  const get = name => section.querySelector('#tab-audio-' + name);
  const start = get('start');
  const language = get('language');
  const share = get('share');
  const shareSettings = get('share-settings');
  const title = get('title');
  const sharedLink = get('shared-link');
  const stop = get('stop');
  const mute = get('mute');
  const muteStatus = get('mute-status');
  const recording = get('recording');
  const leave = get('leave');
  const status = get('status');
  const blocks = get('blocks');
  const copy = get('copy');
  const text = get('text');
  const Context = window.AudioContext;
  const supported = window.isSecureContext && Boolean(navigator.mediaDevices?.getDisplayMedia && Context && window.AudioWorkletNode);
  let session;

  share.onchange = () => { shareSettings.hidden = !share.checked; };

  async function sharedRequest(action, {token, query = {}, body, keepalive = false} = {}) {
    const headers = {'X-Livetext': '1'};
    if (token) headers['X-Livetext-Tab'] = token;
    const response = await fetch('/shared-tab/' + action + '?' + new URLSearchParams(query), {
      method: 'POST', headers, body, keepalive,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Kunde inte dela flikljudet.');
    return data;
  }

  function showSharedJob(run, data) {
    sharedLink.href = '/?job=' + data.job;
    sharedLink.hidden = false;
    if (run.part !== undefined && run.part !== data.part) run.rotated = true;
    run.part = data.part;
  }

  function archive(run, block) {
    const pcm = new ArrayBuffer(block.samples.length * 2);
    const view = new DataView(pcm);
    block.samples.forEach((value, index) => {
      view.setInt16(index * 2, Math.max(-32768, Math.min(32767, Math.round(value * 32768))), true);
    });
    run.pendingUploads++;
    const upload = run.uploads.then(async () => {
      const options = {token: run.token, query: {number: block.number}, body: pcm};
      try {
        return await sharedRequest('audio', options);
      } catch (error) {
        if (!(error instanceof TypeError)) throw error;
        return sharedRequest('audio', options);
      }
    });
    block.upload = run.uploads = upload;
    upload.then(data => {
      if (session === run) showSharedJob(run, data);
    }, error => finish(run, error.message || 'Kunde inte spara flikljudet.')).finally(() => run.pendingUploads--);
  }

  function publishText(run, block, transcript) {
    if (!block.upload) return;
    const write = block.upload.then(() => sharedRequest('text', {
      token: run.token, query: {number: block.number}, body: transcript,
    }));
    run.textWrites.add(write);
    write.catch(error => {
      if (session === run) finish(run, error.message || 'Kunde inte dela texten.');
    }).finally(() => run.textWrites.delete(write));
  }

  async function recognitionSamples(samples, rate) {
    if (rate === 16000) return samples;
    const context = new OfflineAudioContext(1, samples.length / 3, 16000);
    const buffer = context.createBuffer(1, samples.length, rate);
    buffer.copyToChannel(samples, 0);
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(context.destination);
    source.start();
    return (await context.startRendering()).getChannelData(0);
  }

  function report(run, message) {
    if (session !== run) return;
    const queued = run.queue.length ? ' Väntande block: ' + run.queue.length + '.' : '';
    const dropped = run.dropped ? ' Överhoppade block: ' + run.dropped + '.' : '';
    const rotation = run.rotated ? ' En ny sex­timmarsdel har startat. Du delar fortfarande samma flik.' : '';
    status.textContent = message + queued + dropped + rotation;
  }

  function warnBeforeLeaving(event) {
    event.preventDefault();
    event.returnValue = '';
  }

  document.querySelector('#home-link').addEventListener('click', event => {
    if (!session?.stream || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    leave.showModal();
  });
  get('new-home').onclick = () => leave.close();
  get('stay').onclick = () => leave.close();
  get('end-home').onclick = () => {
    if (session) finish(session, undefined, true);
    location.assign('/');
  };

  mute.onclick = () => {
    const run = session;
    if (!run?.monitor) return;
    const muted = mute.getAttribute('aria-pressed') !== 'true';
    const now = run.context.currentTime;
    run.monitor.gain.cancelScheduledValues(now);
    run.monitor.gain.setTargetAtTime(muted ? 0 : 1, now, 0.01);
    mute.setAttribute('aria-pressed', String(muted));
    muteStatus.textContent = muted ? 'Källan är tyst för dig. Inspelningen fortsätter.' : 'Källan hörs igen.';
  };

  function finish(run, message, leaving = false) {
    if (session !== run) return;
    session = undefined;
    window.removeEventListener('beforeunload', warnBeforeLeaving);
    document.body.classList.remove('recording');
    recording.hidden = mute.hidden = true;
    mute.setAttribute('aria-pressed', 'false');
    muteStatus.textContent = '';
    if (leave.open) leave.close();
    run.stream?.getTracks().forEach(track => track.stop());
    run.worker?.terminate();
    run.capture?.port.close();
    run.context?.close().catch(() => {});
    run.queue.length = 0;
    if (run.token) {
      const end = () => sharedRequest('stop', {token: run.token, keepalive: true}).catch(() => {});
      if (leaving) end();
      else Promise.allSettled([run.uploads, ...run.textWrites]).then(end);
    }
    start.disabled = language.disabled = share.disabled = title.disabled = !supported;
    stop.disabled = true;
    if (message) status.textContent = message + (run.dropped ? ' Överhoppade block: ' + run.dropped + '.' : '');
  }

  function appendBlock(block, transcript) {
    const row = document.createElement('li');
    const time = document.createElement('strong');
    const from = block.number * 30;
    time.textContent = localTime(from) + '–' + localTime(from + 30);
    const paragraph = document.createElement('p');
    paragraph.textContent = transcript || 'Inget tal identifierades i blocket.';
    row.append(time, paragraph);
    blocks.append(row);
    if (transcript) {
      text.value += (text.value ? '\n\n' : '') + transcript;
      copy.hidden = false;
    }
  }

  function processQueue(run) {
    if (session !== run || !run.ready || run.block) return;
    while (run.queue.length) {
      const block = run.queue.shift();
      if (!block.hasSignal) {
        appendBlock(block, '');
        publishText(run, block, '');
        continue;
      }
      run.block = block;
      report(run, 'Transkriberar block ' + (block.number + 1) + ' …');
      recognitionSamples(block.samples, run.context.sampleRate).then(samples => {
        if (session === run) run.worker.postMessage(samples, [samples.buffer]);
      }).catch(() => finish(run, 'Ljudet kunde inte förberedas för talmodellen.'));
      return;
    }
    report(run, run.received ? 'Lyssnar på flikljudet …' : 'Lyssnar. Första blocket samlas in …');
  }

  start.onclick = async () => {
    if (session || !supported) return;
    const run = {queue: [], dropped: 0, language: language.value, shared: share.checked,
      uploads: Promise.resolve(), pendingUploads: 0, textWrites: new Set()};
    session = run;
    start.disabled = language.disabled = share.disabled = title.disabled = true;
    status.textContent = 'Välj en webbläsarflik och dela dess ljud.';
    try {
      const rate = 48000;
      const context = run.context = new Context({sampleRate: rate});
      const resumed = context.resume().then(() => true, () => false);
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: {displaySurface: 'browser'},
        audio: {suppressLocalAudioPlayback: true},
        selfBrowserSurface: 'exclude',
        systemAudio: 'exclude',
        surfaceSwitching: 'exclude',
      });
      run.stream = stream;
      if (session !== run) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }

      const [videoTrack] = stream.getVideoTracks();
      const [audioTrack] = stream.getAudioTracks();
      const surface = videoTrack?.getSettings().displaySurface;
      if (surface && surface !== 'browser') {
        return finish(run, 'Välj en webbläsarflik i stället för en skärm eller ett fönster.');
      }
      if (!audioTrack || audioTrack.readyState !== 'live') {
        return finish(run, 'Fliken delade inget ljud. Välj fliken igen och slå på delning av flikens ljud.');
      }
      for (const track of [audioTrack, videoTrack]) {
        track?.addEventListener('ended', () => finish(run, 'Delningen har avslutats.'), {once: true});
      }
      stop.disabled = false;
      recording.textContent = run.shared ? 'Spelar in · delas med redaktionen' : 'Spelar in · lokalt';
      recording.hidden = false;
      document.body.classList.add('recording');
      window.addEventListener('beforeunload', warnBeforeLeaving);
      if (!await resumed || context.sampleRate !== rate) throw new Error('Webbläsaren kunde inte starta lokal ljudbearbetning.');
      await context.audioWorklet.addModule('/tab-audio-worklet.js');
      if (session !== run) return;
      if (run.shared) {
        const data = await sharedRequest('start', {query: {title: title.value}});
        run.token = data.token;
        if (session !== run) {
          sharedRequest('stop', {token: run.token, keepalive: true}).catch(() => {});
          return;
        }
        showSharedJob(run, {...data, part: 0});
      } else {
        sharedLink.hidden = true;
      }

      const worker = run.worker = createLocalTranscriptionWorker(run.language);
      const source = context.createMediaStreamSource(new MediaStream([audioTrack]));
      const capture = new AudioWorkletNode(context, 'tab-audio-blocks');
      if (audioTrack.getSettings().suppressLocalAudioPlayback === true) {
        run.monitor = context.createGain();
        source.connect(run.monitor).connect(context.destination);
        mute.hidden = false;
        mute.disabled = false;
      } else {
        muteStatus.textContent = 'Den här webbläsaren kan inte tysta källan från Livetext.';
      }
      run.capture = capture;
      blocks.replaceChildren();
      text.value = '';
      text.hidden = copy.hidden = true;

      capture.port.onmessage = ({data}) => {
        if (session !== run) return;
        run.received = true;
        if (run.shared) {
          if (run.pendingUploads >= 3) {
            finish(run, 'Servern hinner inte ta emot flikljudet. Delningen avslutades.');
            return;
          }
          archive(run, data);
        }
        if (run.queue.length === 3) {
          const dropped = run.queue.shift();
          publishText(run, dropped, 'Transkriberingen hoppades över. Ljudet finns sparat.');
          run.dropped++;
        }
        run.queue.push(data);
        if (!run.ready) report(run, 'Förbereder talmodellen …');
        else if (run.block) report(run, 'Transkriberar block ' + (run.block.number + 1) + ' …');
        else processQueue(run);
      };
      capture.onprocessorerror = () => finish(run, 'Ljudbearbetningen avbröts.');
      worker.onmessage = ({data}) => {
        if (session !== run) return;
        if (data.error) return finish(run, data.error);
        if (data.progress) {
          if (!run.ready) report(run, data.progress);
          return;
        }
        if (data.ready) run.ready = true;
        else if (run.block) {
          appendBlock(run.block, data.text);
          publishText(run, run.block, data.text);
          run.block = undefined;
        }
        processQueue(run);
      };
      worker.onerror = () => finish(run, 'Talmodellen kunde inte starta.');
      source.connect(capture).connect(context.destination);
      report(run, 'Förbereder talmodellen …');
      worker.postMessage({prepare: true});
    } catch (error) {
      const message = error.name === 'NotAllowedError' || error.name === 'AbortError'
        ? 'Ingen flik delades.' : error.message || 'Kunde inte läsa flikens ljud.';
      finish(run, message);
    }
  };

  stop.onclick = () => { if (session) finish(session, 'Delningen har avslutats.'); };
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(text.value);
      status.textContent = 'Texten är kopierad.';
    } catch {
      text.hidden = false;
      text.focus();
      text.select();
    }
  };
  window.addEventListener('pagehide', () => { if (session) finish(session, undefined, true); });
  start.disabled = !supported;
  if (!supported) status.textContent = 'Flikdelning kräver en kompatibel webbläsare på datorn och en HTTPS-adress eller localhost.';
  section.hidden = false;
}

initTabAudio();
