function initDictation() {
  const section = document.querySelector('#dictation');
  const start = section.querySelector('#dictation-start');
  const stop = section.querySelector('#dictation-stop');
  const language = section.querySelector('#dictation-language');
  const status = section.querySelector('#dictation-status');
  const text = section.querySelector('#dictation-text');
  const copy = section.querySelector('#dictation-copy');
  const AudioContext = window.AudioContext || window.webkitAudioContext;
  const supported = window.isSecureContext && navigator.mediaDevices?.getUserMedia && AudioContext &&
    window.AudioWorkletNode && window.OfflineAudioContext;
  let session;

  function closeMicrophone(run) {
    clearTimeout(run.flushTimer);
    run.stream?.getTracks().forEach(track => track.stop());
    run.capture?.port.close();
    if (run.context && run.context.state !== 'closed') run.context.close().catch(() => {});
    document.body.classList.remove('recording');
  }

  function finish(run, message) {
    if (session !== run) return;
    session = undefined;
    closeMicrophone(run);
    run.worker?.terminate();
    start.disabled = language.disabled = false;
    stop.disabled = true;
    status.textContent = message;
  }

  function processQueue(run) {
    if (session !== run || run.processing) return;
    if (run.flushed && !run.queue.length) {
      finish(run, run.stopMessage || (run.transcribed ? 'Dikteringen är klar.' : 'Inget tal identifierades.'));
      return;
    }
    if (!run.ready) return;
    const samples = run.queue.shift();
    if (!samples) {
      if (!run.stopping) status.textContent = 'Spelar in … Texten visas efter varje 30-sekundersblock.';
      return;
    }
    run.processing = true;
    status.textContent = run.stopping ? 'Transkriberar det sista ljudet …' : 'Spelar in och transkriberar …';
    recognitionSamples(samples, run.rate).then(ready => {
      if (session === run) run.worker.postMessage(ready, [ready.buffer]);
    }).catch(() => finish(run, 'Ljudet kunde inte förberedas. Du kan kopiera texten som redan är klar.'));
  }

  function stopRecording(run, message) {
    if (session !== run || run.stopping) return;
    run.stopping = true;
    run.stopMessage = message;
    stop.disabled = true;
    status.textContent = 'Tar hand om det sista ljudet …';
    run.flushTimer = setTimeout(() => {
      if (session !== run) return;
      run.stopMessage = 'Kunde inte läsa slutet av inspelningen. Texten som blev klar finns kvar.';
      run.flushed = true;
      closeMicrophone(run);
      processQueue(run);
    }, 2500);
    run.context.resume().catch(() => {});
    run.capture.port.postMessage('flush');
  }

  start.onclick = async () => {
    if (session) return;
    const run = {queue: [], ready: false};
    session = run;
    start.disabled = language.disabled = true;
    status.textContent = 'Väntar på mikrofonen …';
    try {
      // Resume during the click so the audio context can run on mobile Safari.
      const context = run.context = new AudioContext();
      const resumed = context.resume();
      resumed.catch(() => {});
      const stream = await navigator.mediaDevices.getUserMedia({audio: true});
      if (session !== run) {
        stream.getTracks().forEach(track => track.stop());
        return;
      }
      run.stream = stream;
      await resumed;
      await context.audioWorklet.addModule('/tab-audio-worklet.js');
      if (session !== run) return;
      run.rate = context.sampleRate;
      const capture = run.capture = new AudioWorkletNode(context, 'tab-audio-blocks');
      const worker = run.worker = createLocalTranscriptionWorker(language.value);
      capture.onprocessorerror = () => finish(run, 'Inspelningen avbröts. Du kan kopiera texten som redan är klar.');
      capture.port.onmessage = ({data}) => {
        if (session !== run) return;
        if (data.flushed) {
          run.flushed = true;
          closeMicrophone(run);
        } else if (data.hasSignal) {
          run.queue.push(data.samples);
          if (run.queue.length >= 8) stopRecording(run, 'Inspelningen stannade när talmodellen behövde hinna ikapp. Starta igen för att fortsätta.');
        }
        processQueue(run);
      };
      worker.onerror = () => finish(run, 'Talmodellen kunde inte starta.');
      worker.onmessage = ({data}) => {
        if (session !== run) return;
        if (data.error) return finish(run, data.error);
        if (data.progress) {
          if (!run.ready) status.textContent = 'Spelar in · ' + data.progress;
          return;
        }
        if (data.ready) run.ready = true;
        else {
          if (data.text) {
            const addition = (text.value.trim() ? '\n\n' : '') + data.text;
            text.setRangeText(addition, text.value.length, text.value.length, 'preserve');
            run.transcribed = true;
            copy.disabled = false;
          }
          run.processing = false;
        }
        processQueue(run);
      };
      for (const track of stream.getAudioTracks()) track.addEventListener('ended', () => stopRecording(run), {once: true});
      context.createMediaStreamSource(stream).connect(capture).connect(context.destination);
      stop.disabled = false;
      document.body.classList.add('recording');
      status.textContent = 'Spelar in och förbereder talmodellen …';
      worker.postMessage({prepare: true});
    } catch (error) {
      finish(run, error.name === 'NotAllowedError' ? 'Tillåt mikrofonen för att diktera.' : 'Kunde inte starta mikrofonen.');
    }
  };

  stop.onclick = () => { if (session) stopRecording(session); };
  text.oninput = () => { copy.disabled = !text.value; };
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(text.value);
      if (!session) status.textContent = 'Texten är kopierad.';
    } catch {
      text.focus();
      text.select();
      if (!session) status.textContent = 'Texten är markerad. Kopiera med webbläsarens kopieringskommando.';
    }
  };
  window.addEventListener('pagehide', () => {
    if (session) finish(session, 'Inspelningen stoppades.');
  });

  section.hidden = false;
  start.disabled = !supported;
  if (!supported) status.textContent = 'Den här webbläsaren kan inte spela in diktering från mikrofonen.';
}

initDictation();
