function initTabAudio() {
  const section = document.querySelector('#tab-audio');
  const get = name => section.querySelector('#tab-audio-' + name);
  const start = get('start');
  const language = get('language');
  const stop = get('stop');
  const status = get('status');
  const blocks = get('blocks');
  const copy = get('copy');
  const text = get('text');
  const Context = window.AudioContext;
  const supported = window.isSecureContext && Boolean(navigator.mediaDevices?.getDisplayMedia && Context && window.AudioWorkletNode);
  let session;

  function report(run, message) {
    if (session !== run) return;
    const queued = run.queue.length ? ' Väntande block: ' + run.queue.length + '.' : '';
    const dropped = run.dropped ? ' Överhoppade block: ' + run.dropped + '.' : '';
    status.textContent = message + queued + dropped;
  }

  function finish(run, message) {
    if (session !== run) return;
    session = undefined;
    run.stream?.getTracks().forEach(track => track.stop());
    run.worker?.terminate();
    run.capture?.port.close();
    run.context?.close().catch(() => {});
    run.queue.length = 0;
    start.disabled = language.disabled = !supported;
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
        continue;
      }
      run.block = block;
      report(run, 'Transkriberar block ' + (block.number + 1) + ' …');
      run.worker.postMessage(block.samples, [block.samples.buffer]);
      return;
    }
    report(run, run.received ? 'Lyssnar på flikljudet …' : 'Lyssnar. Första blocket samlas in …');
  }

  start.onclick = async () => {
    if (session || !supported) return;
    const run = {queue: [], dropped: 0, language: language.value};
    session = run;
    start.disabled = language.disabled = true;
    status.textContent = 'Välj en webbläsarflik och dela dess ljud.';
    try {
      const context = run.context = new Context({sampleRate: 16000});
      const resumed = context.resume().then(() => true, () => false);
      const stream = await navigator.mediaDevices.getDisplayMedia({
        video: {displaySurface: 'browser'},
        audio: {suppressLocalAudioPlayback: false},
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
      if (!await resumed || context.sampleRate !== 16000) throw new Error('Webbläsaren kunde inte starta lokal ljudbearbetning.');
      await context.audioWorklet.addModule('/tab-audio-worklet.js');
      if (session !== run) return;

      const worker = run.worker = createLocalTranscriptionWorker(run.language);
      const source = context.createMediaStreamSource(new MediaStream([audioTrack]));
      const capture = new AudioWorkletNode(context, 'tab-audio-blocks');
      run.capture = capture;
      blocks.replaceChildren();
      text.value = '';
      text.hidden = copy.hidden = true;

      capture.port.onmessage = ({data}) => {
        if (session !== run) return;
        run.received = true;
        if (run.queue.length === 3) {
          run.queue.shift();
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
  window.addEventListener('pagehide', () => { if (session) finish(session); });
  start.disabled = !supported;
  if (!supported) status.textContent = 'Flikdelning kräver en kompatibel webbläsare på datorn och en HTTPS-adress eller localhost.';
  section.hidden = false;
}

initTabAudio();
