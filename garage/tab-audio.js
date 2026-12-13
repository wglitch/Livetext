function initTabAudio() {
  const section = document.querySelector('#tab-audio');
  const get = name => section.querySelector('#tab-audio-' + name);
  const start = get('start');
  const language = get('language');
  const share = get('share');
  const shareSettings = get('share-settings');
  const title = get('title');
  const sharedLink = get('shared-link');
  const localLink = get('local-link');
  const stop = get('stop');
  const mute = get('mute');
  const muteStatus = get('mute-status');
  const recording = get('recording');
  const leave = get('leave');
  const status = get('status');
  const blocks = get('blocks');
  const sentenceHelp = get('sentence-help');
  const bookmarkFeedback = get('bookmark-status');
  const copy = get('copy');
  const text = get('text');
  const Context = window.AudioContext;
  const supported = window.isSecureContext && Boolean(navigator.mediaDevices?.getDisplayMedia && Context && window.AudioWorkletNode);
  let session;

  function updateSharingMode() {
    shareSettings.hidden = !share.checked;
    document.body.classList.toggle('local-file-page', !share.checked);
    document.body.classList.toggle('tab-file-page', share.checked);
  }

  share.onchange = updateSharingMode;
  updateSharingMode();

  async function sharedRequest(action, {token, query = {}, body, keepalive = false, json = false} = {}) {
    const headers = {'X-Livetext': '1'};
    if (token) headers['X-Livetext-Tab'] = token;
    if (json) headers['Content-Type'] = 'application/json';
    const response = await fetch('/shared-tab/' + action + '?' + new URLSearchParams(query), {
      method: 'POST', headers, body, keepalive,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Kunde inte dela webbläsarljudet.');
    return data;
  }

  function showSharedJob(run, data) {
    sharedLink.href = '/?job=' + data.job;
    sharedLink.hidden = false;
    if (run.part !== undefined && run.part !== data.part) run.rotated = true;
    run.part = data.part;
  }

  function pcm16(samples) {
    const pcm = new ArrayBuffer(samples.length * 2);
    const view = new DataView(pcm);
    samples.forEach((value, index) => {
      view.setInt16(index * 2, Math.max(-32768, Math.min(32767, Math.round(value * 32768))), true);
    });
    return pcm;
  }

  function archiveLocal(run, block) {
    const part = Math.floor(block.number / 720);
    const start = (block.number % 720) * 30;
    let job = run.localParts.get(part);
    const first = !job;
    if (first) {
      job = {id: crypto.randomUUID(), title: 'Ljud från webbläsare · ' + clock.format(Date.now()), created: Date.now()};
      if (part > 0) job.title += ' · del ' + (part + 1);
      run.localParts.set(part, job);
    }
    const pcm = new Blob([pcm16(block.samples)]);
    block.local = run.localWrites = run.localWrites.then(async () => {
      const saved = await localJobStorage.appendTab(job, {
        start, duration: block.samples.length / run.context.sampleRate, transcript: '', pendingTranscript: true,
      }, pcm, first);
      if (!saved) throw new Error('Det lokala jobbet har raderats eller gått ut.');
      run.localSaved = true;
      if (session === run || !session) {
        localLink.href = '/transkribera-ljudfil#local=' + encodeURIComponent(job.id);
        localLink.hidden = false;
      }
      return {id: job.id, start};
    });
    block.local.catch(() => finish(run, 'Kunde inte spara webbläsarljudet lokalt. Webbplatsens lagringsutrymme kan vara fullt.'));
  }

  function archive(run, block) {
    const pcm = pcm16(block.samples);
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
    }, error => finish(run, error.message || 'Kunde inte spara webbläsarljudet.')).finally(() => run.pendingUploads--);
  }

  function publishText(run, block, transcript, sentences = []) {
    const write = block.local
      ? block.local.then(({id, start}) => localJobStorage.tabText(id, start, transcript, sentences))
      : block.upload?.then(() => sharedRequest('text', {
        token: run.token, query: {number: block.number},
        body: JSON.stringify({text: transcript, sentences}), json: true,
      }));
    if (!write) return;
    run.textWrites.add(write);
    write.catch(error => {
      if (session === run) finish(run, error.message || 'Kunde inte dela texten.');
    }).finally(() => run.textWrites.delete(write));
    return write;
  }

  async function recognitionSamples(samples, rate) {
    if (rate === 16000) return samples;
    const context = new OfflineAudioContext(1, Math.max(1, Math.ceil(samples.length / 3)), 16000);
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
  get('end-home').onclick = async () => {
    if (session) await stopCapture(session, 'Delningen har avslutats.', true);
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
    run.drained?.();
    if (run.token) {
      const end = () => sharedRequest('stop', {token: run.token, keepalive: true}).catch(() => {});
      if (leaving) end();
      else Promise.allSettled([run.uploads, ...run.textWrites]).then(end);
    }
    start.disabled = language.disabled = share.disabled = title.disabled = !supported;
    stop.disabled = true;
    if (message) status.textContent = message + (run.dropped ? ' Överhoppade block: ' + run.dropped + '.' : '');
  }

  async function stopCapture(run, message, leaving = false) {
    if (session !== run || run.stopping) return;
    run.stopping = true;
    stop.disabled = true;
    if (!run.shared && run.capture) {
      status.textContent = 'Sparar sista ljudet lokalt …';
      await new Promise(resolve => {
        const timer = setTimeout(resolve, 750);
        run.flushed = () => {
          clearTimeout(timer);
          resolve();
        };
        run.capture.port.postMessage('flush');
      });
      if (session !== run) return;
      run.stream?.getTracks().forEach(track => track.stop());
      if (!leaving && (run.queue.length || run.block)) {
        recording.textContent = 'Slutför transkriberingen lokalt';
        await new Promise(resolve => {
          const timer = setTimeout(resolve, 25000);
          run.drained = () => {
            clearTimeout(timer);
            resolve();
          };
          processQueue(run);
        });
      }
      try {
        await Promise.all([run.localWrites, ...run.textWrites]);
        if (run.localSaved) message = 'Ljudet från webbläsaren sparades lokalt och finns på startsidan.';
      } catch {
        message = 'Kunde inte spara hela webbläsarljudet lokalt.';
      }
    }
    finish(run, message, leaving);
  }

  function sentencesFromWords(words, duration) {
    const sentences = [];
    let parts = [];
    let offset;
    let end;
    let paragraph;
    for (const word of words ?? []) {
      const [startTime, endTime] = word.timestamp ?? [];
      const value = word.text.trim();
      if (!value) continue;
      if (!parts.length) {
        if (!Number.isFinite(startTime) || startTime < 0 || startTime >= duration) return [];
        offset = startTime;
        paragraph = end !== undefined && startTime - end >= 0.75;
      }
      parts.push(value);
      end = Number.isFinite(endTime) ? Math.min(duration, endTime) : duration;
      const ending = value.replace(/["”»’')\]}]+$/u, '').toLowerCase();
      if (/[!?]$/.test(ending) || (/\.$/.test(ending) &&
          !/^(?:bl\.a|t\.ex|t\.o\.m|fr\.o\.m|dvs|etc|mr|mrs|ms|dr|prof|st|kl|ca|[a-zåäö0-9])\.$/u.test(ending))) {
        if (!(end > offset)) return [];
        sentences.push({text: parts.join(' '), offset, end, paragraph});
        parts = [];
      }
    }
    if (parts.length && end > offset) sentences.push({text: parts.join(' '), offset, end, paragraph});
    return sentences;
  }

  function sentencesFromSegments(transcript, chunks, duration, language) {
    const segmenter = new Intl.Segmenter(language === 'swedish' ? 'sv' : 'en', {granularity: 'sentence'});
    const starts = new Map();
    const ends = new Map();
    let text = '';
    for (const chunk of chunks ?? []) {
      const part = chunk.text.trim();
      if (!part) continue;
      if (text) text += ' ';
      const [start, end] = chunk.timestamp ?? [];
      starts.set(text.length, start);
      text += part;
      ends.set(text.length, end);
    }
    return Array.from(segmenter.segment(text || transcript), part => {
      const sentence = part.segment.trim();
      const first = part.index + part.segment.length - part.segment.trimStart().length;
      const offset = starts.get(first);
      const finish = ends.get(first + sentence.length);
      const end = Number.isFinite(finish) ? Math.min(finish, duration) : null;
      const timed = Number.isFinite(offset) && offset >= 0 && end !== null && offset < end;
      return {text: sentence, offset: timed ? offset : null, end: timed ? end : null, paragraph: false};
    }).filter(sentence => sentence.text);
  }

  function appendBlock(block, transcript, sentences = [], savedText) {
    const row = document.createElement('li');
    const time = document.createElement('strong');
    const from = block.number * 30;
    time.textContent = localTime(from) + '–' + localTime(Math.ceil(from + block.duration));
    row.append(time);
    if (sentences.length) {
      sentenceHelp.hidden = false;
      renderSentenceControls(row, from, sentences, {
        feedback: bookmarkFeedback,
        async save(marked, index) {
          await savedText;
          if (block.local) {
            const {id, start} = await block.local;
            if (!await localJobStorage.bookmark(id, start, marked, index)) {
              throw new Error('Det lokala jobbet finns inte längre.');
            }
            return marked;
          }
          const {job} = await block.upload;
          return setSharedBookmark(job, (block.number % 720) * 30, marked, index);
        },
      });
    } else {
      const paragraph = document.createElement('p');
      paragraph.textContent = transcript || 'Inget tal identifierades i blocket.';
      row.append(paragraph);
    }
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
    if (run.stopping) run.drained?.();
    else report(run, run.received ? 'Lyssnar på webbläsarljudet …' : 'Lyssnar. Första blocket samlas in …');
  }

  start.onclick = async () => {
    if (session || !supported) return;
    const run = {queue: [], dropped: 0, language: language.value, shared: share.checked,
      uploads: Promise.resolve(), pendingUploads: 0, textWrites: new Set(),
      localWrites: Promise.resolve(), localParts: new Map()};
    session = run;
    start.disabled = language.disabled = share.disabled = title.disabled = true;
    localLink.hidden = true;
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
        track?.addEventListener('ended', () => stopCapture(run, 'Delningen har avslutats.'), {once: true});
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

      const worker = run.worker = createLocalTranscriptionWorker(run.language, true);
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
      sentenceHelp.hidden = bookmarkFeedback.hidden = true;
      text.value = '';
      text.hidden = copy.hidden = true;

      capture.port.onmessage = ({data}) => {
        if (session !== run) return;
        if (data.flushed) {
          run.flushed?.();
          return;
        }
        run.received = true;
        data.duration = data.samples.length / context.sampleRate;
        if (run.shared) {
          if (run.pendingUploads >= 3) {
            finish(run, 'Servern hinner inte ta emot webbläsarljudet. Delningen avslutades.');
            return;
          }
          archive(run, data);
        } else {
          archiveLocal(run, data);
        }
        if (run.stopping && data.duration < 0.5) {
          publishText(run, data, '');
          return;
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
          const {duration} = run.block;
          const timed = sentencesFromWords(data.words, duration);
          const sentences = timed.length ? timed : sentencesFromSegments(data.text, data.chunks, duration, run.language);
          const savedText = publishText(run, run.block, data.text, sentences);
          appendBlock(run.block, data.text, sentences, savedText);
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

  stop.onclick = () => { if (session) stopCapture(session, 'Delningen har avslutats.'); };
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
