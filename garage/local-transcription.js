async function recognitionSamples(samples, rate) {
  if (rate === 16000) return samples;
  const context = new OfflineAudioContext(1, Math.max(1, Math.ceil(samples.length * 16000 / rate)), 16000);
  const buffer = context.createBuffer(1, samples.length, rate);
  buffer.copyToChannel(samples, 0);
  const source = context.createBufferSource();
  source.buffer = buffer;
  source.connect(context.destination);
  source.start();
  return (await context.startRendering()).getChannelData(0);
}

async function readLocalAudio(file) {
  const Context = window.AudioContext || window.webkitAudioContext;
  const OfflineContext = window.OfflineAudioContext || window.webkitOfflineAudioContext;
  if (!Context || !OfflineContext) throw new Error('Webbläsaren kan inte läsa ljud. Prova Safari, Chrome eller Edge.');
  const context = new Context();
  let decoded;
  try {
    decoded = await context.decodeAudioData(await file.arrayBuffer());
  } finally {
    await context.close();
  }
  const rate = 16000;
  const offline = new OfflineContext(1, Math.max(1, Math.ceil(decoded.duration * rate)), rate);
  const source = offline.createBufferSource();
  source.buffer = decoded;
  source.connect(offline.destination);
  source.start();
  return (await offline.startRendering()).getChannelData(0);
}


function createLocalTranscriptionWorker(language = 'swedish', sentenceTiming = false) {
  const model = language === 'english'
    ? {id: 'Xenova/whisper-base', revision: '64da57285918e20ea79ea5c88eed7197933abaa8', language: 'english', name: 'Whisper'}
    : {id: 'onnx-community/kb-whisper-base-ONNX', revision: 'c55e1df3a2f5e3abaf0c35abbe3c8dc3189e2195', language: 'swedish', name: 'KB-Whisper'};
  // This KB-Whisper export exposes segment timestamps but lacks decoder attention outputs.
  const wordTiming = sentenceTiming && language === 'english';
  const source = `
  const model = ${JSON.stringify(model)};
  let wordTiming = ${wordTiming};
  let transcriber;
  self.onmessage = async ({ data: samples }) => {
    const prepare = samples?.prepare === true;
    try {
      if (!transcriber) {
        self.postMessage({ progress: 'Hämtar och förbereder talmodellen …' });
        const { env, pipeline } = await import('https://cdn.jsdelivr.net/npm/@huggingface/transformers@3.7.2/dist/transformers.min.js');
        env.allowLocalModels = false;
        const wasmRoot = 'https://cdn.jsdelivr.net/npm/onnxruntime-web@1.22.0-dev.20250409-89f8206ba4/dist/';
        env.backends.onnx.wasm.numThreads = 1;
        env.backends.onnx.wasm.wasmPaths = {
          mjs: wasmRoot + 'ort-wasm-simd-threaded.mjs',
          wasm: wasmRoot + 'ort-wasm-simd-threaded.wasm',
        };
        transcriber = await pipeline('automatic-speech-recognition', model.id, {
          revision: model.revision,
          device: 'wasm',
          dtype: 'q8',
        });
      }
      if (prepare) {
        self.postMessage({ ready: true });
        return;
      }
      self.postMessage({ progress: 'Transkriberar ljudet …' });
      const options = {
        language: model.language,
        task: 'transcribe',
        chunk_length_s: 30,
        stride_length_s: 5,
      };
      if (wordTiming) {
        try {
          const result = await transcriber(samples, {...options, return_timestamps: 'word'});
          self.postMessage({text: result.text.trim(), words: result.chunks});
          return;
        } catch (error) {
          console.warn('Livetext: could not read word timings', error);
          wordTiming = false;
        }
      }
      const result = await transcriber(samples, {...options, return_timestamps: true});
      self.postMessage({text: result.text.trim(), chunks: result.chunks});
    } catch (error) {
      console.error('Livetext: local transcription failed', error);
      const message = transcriber
        ? 'Modellen kunde inte transkribera ljudet.'
        : model.name + ' kunde inte laddas. Kontrollera nätanslutningen och försök igen.';
      self.postMessage({ error: message });
    }
  };
`;
  const url = URL.createObjectURL(new Blob([source], {type: 'text/javascript'}));
  try {
    return new Worker(url, {type: 'module'});
  } finally {
    URL.revokeObjectURL(url);
  }
}

const localJobStorage = (() => {
  const retention = 24 * 60 * 60 * 1000;
  const oldRetention = 48 * 60 * 60 * 1000;
  const expiresAt = job => Math.min(job.expires, (job.savedAt ?? job.expires - oldRetention) + retention);
  let database;

  function open() {
    database ??= new Promise((resolve, reject) => {
      const request = indexedDB.open('livetext-local', 2);
      request.onupgradeneeded = event => {
        if (event.oldVersion < 1) request.result.createObjectStore('jobs', {keyPath: 'id'});
        request.result.createObjectStore('tabAudio', {keyPath: ['id', 'start']});
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    }).catch(error => {
      database = undefined;
      throw error;
    });
    return database;
  }

  async function transact(operation) {
    const db = await open();
    return new Promise((resolve, reject) => {
      const transaction = db.transaction(['jobs', 'tabAudio'], 'readwrite');
      const store = transaction.objectStore('jobs');
      let result;
      transaction.oncomplete = () => resolve(result);
      transaction.onabort = () => reject(transaction.error);
      operation(store, value => { result = value; }, transaction.objectStore('tabAudio'));
    });
  }

  function tabRange(id) {
    return IDBKeyRange.bound([id, 0], [id, Number.MAX_SAFE_INTEGER]);
  }

  function wavFromParts(parts) {
    const bytes = parts.reduce((total, part) => total + part.pcm.size, 0);
    const rate = 48000;
    const header = new ArrayBuffer(44);
    const view = new DataView(header);
    const tag = (offset, text) => [...text].forEach((character, i) => view.setUint8(offset + i, character.charCodeAt(0)));
    tag(0, 'RIFF');
    view.setUint32(4, bytes + 36, true);
    tag(8, 'WAVEfmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, rate, true);
    view.setUint32(28, rate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    tag(36, 'data');
    view.setUint32(40, bytes, true);
    return new Blob([header, ...parts.map(part => part.pcm)], {type: 'audio/wav'});
  }

  function access(id, update, includeAudio = false) {
    return transact((store, done, audio) => {
      const request = store.get(id);
      request.onsuccess = () => {
        const job = request.result;
        if (!job) return;
        if (expiresAt(job) <= Date.now()) {
          store.delete(id);
          audio.delete(tabRange(id));
          return;
        }
        if (update) {
          if (job.savedAt === undefined) job.savedAt = job.expires - oldRetention;
          update(job);
          store.put(job);
        }
        const result = {...job, expires: expiresAt(job)};
        if (includeAudio && job.tabRecording) {
          const chunks = audio.getAll(tabRange(id));
          chunks.onsuccess = () => done({...result, audio: wavFromParts(chunks.result)});
        } else {
          done(result);
        }
      };
    });
  }

  return {
    list: () => transact((store, done, audio) => {
      const jobs = [];
      const request = store.openCursor();
      request.onsuccess = () => {
        const cursor = request.result;
        if (!cursor) return done(jobs);
        const {id, title, created, tabRecording} = cursor.value;
        if (expiresAt(cursor.value) <= Date.now()) {
          cursor.delete();
          audio.delete(tabRange(id));
        }
        else jobs.push({id, title, created: created / 1000, ended: created / 1000, local: true, tabRecording});
        cursor.continue();
      };
    }),
    get: id => access(id, undefined, true),
    bookmark: (id, start, marked, sentence) => access(id, job => {
      const block = job.blocks.find(block => block.start === start);
      if (sentence === undefined) block.bookmarked = marked;
      else block.sentences[sentence].bookmarked = marked;
    }),
    save: job => {
      const savedAt = Date.now();
      const saved = {...job, id: crypto.randomUUID(), savedAt, expires: savedAt + retention};
      return transact((store, done) => {
        store.add(saved);
        done(saved);
      });
    },
    appendTab: (job, block, pcm, first) => transact((store, done, audio) => {
      const request = store.get(job.id);
      request.onsuccess = () => {
        if (!request.result && !first) return;
        const current = request.result ?? {
          ...job, tabRecording: true, blocks: [], text: '', savedAt: job.created, expires: job.created + retention,
        };
        if (expiresAt(current) <= Date.now()) return;
        if (current.blocks.some(item => item.start === block.start)) return done(true);
        current.blocks.push(block);
        audio.add({id: job.id, start: block.start, pcm});
        store.put(current);
        done(true);
      };
    }),
    tabText: (id, start, transcript, sentences) => access(id, job => {
      const block = job.blocks.find(item => item.start === start);
      if (block) {
        block.transcript = transcript;
        block.sentences = sentences;
        block.pendingTranscript = false;
        job.text = job.blocks.map(item => item.transcript).filter(Boolean).join('\n\n');
      }
    }),
    remove: id => transact((store, done, audio) => {
      store.delete(id);
      audio.delete(tabRange(id));
    }),
  };
})();

let localJob;
let localAudioUrl;
let localClipEnd;
let localPlaybackFrame;
let localExpiryTimer;
const localTime = seconds => {
  const whole = Math.floor(seconds);
  return String(Math.floor(whole / 60)).padStart(2, '0') + ':' + String(whole % 60).padStart(2, '0');
};

async function saveLocalBookmark(start, marked, sentence) {
  if (localJob.id && !await localJobStorage.bookmark(localJob.id, start, marked, sentence)) {
    throw new Error('Det lokala jobbet finns inte längre.');
  }
  const block = localJob.blocks.find(item => item.start === start);
  if (sentence === undefined) block.bookmarked = marked;
  else block.sentences[sentence].bookmarked = marked;
}

function trackLocalPlayback() {
  cancelAnimationFrame(localPlaybackFrame);
  if (!audio.paused && localClipEnd !== undefined) {
    if (audio.currentTime >= localClipEnd) {
      localClipEnd = undefined;
      audio.pause();
    } else {
      localPlaybackFrame = requestAnimationFrame(trackLocalPlayback);
    }
  }
  updatePlayingBlock();
}

function playLocalBlock(block) {
  localClipEnd = block.start + block.duration;
  audio.currentTime = block.start;
  playerStatus.textContent = '';
  audio.play().catch(error => {
    if (error.name !== 'AbortError') playerStatus.textContent = 'Kunde inte spela ljudblocket.';
  });
}

async function shareLocalJob(job, progress) {
  const rate = 48000;
  let decoded;
  if (!job.tabRecording) {
    const context = new AudioContext();
    try {
      decoded = await context.decodeAudioData(await job.audio.arrayBuffer());
    } finally {
      await context.close();
    }
  }

  async function send(query, body) {
    const response = await fetch('/share-local?' + new URLSearchParams({key: job.id, ...query}), {
      method: 'POST', headers: {'X-Livetext': '1'}, body,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || 'Kunde inte dela jobbet.');
    }
    return response.json();
  }

  for (const [index, block] of job.blocks.entries()) {
    progress(index + 1, job.blocks.length);
    let pcm;
    if (job.tabRecording) {
      const offset = 44 + block.start * rate * 2;
      pcm = job.audio.slice(offset, offset + Math.round(block.duration * rate) * 2);
    } else {
      const offline = new OfflineAudioContext(1, Math.round(block.duration * rate), rate);
      const source = offline.createBufferSource();
      source.buffer = decoded;
      source.connect(offline.destination);
      source.start(0, block.start, block.duration);
      const samples = (await offline.startRendering()).getChannelData(0);
      pcm = new ArrayBuffer(samples.length * 2);
      const view = new DataView(pcm);
      for (let frame = 0; frame < samples.length; frame++) {
        view.setInt16(frame * 2, Math.max(-32768, Math.min(32767, Math.round(samples[frame] * 32768))), true);
      }
    }
    const meta = new TextEncoder().encode(JSON.stringify({
      title: job.tabRecording ? browserAudioTitle(job.title) : job.title, text: block.transcript || '', bookmarked: block.bookmarked, sentences: block.sentences,
    }));
    const prefix = new ArrayBuffer(4);
    new DataView(prefix).setUint32(0, meta.byteLength, true);
    await send({start: block.start}, new Blob([prefix, meta, pcm]));
  }
  return send({finish: 1, count: job.blocks.length});
}

function initLocalTranscription() {
  const form = document.querySelector('#local-form');
  const fileInput = document.querySelector('#local-file');
  const transcribe = document.querySelector('#local-start');
  const cancel = document.querySelector('#local-cancel');
  const progress = document.querySelector('#local-progress');
  const layout = document.querySelector('#layout');
  const actions = document.querySelector('#local-actions');
  const save = document.querySelector('#local-save');
  const remove = document.querySelector('#local-delete');
  const share = document.querySelector('#local-share');
  const confirmShare = document.querySelector('#local-share-confirm');
  document.querySelector('#local-share-cancel').onclick = () => confirmShare.close();
  share.onclick = () => confirmShare.showModal();
  document.querySelector('#local-share-submit').onclick = async () => {
    confirmShare.close();
    const job = localJob;
    share.disabled = remove.disabled = true;
    feedback.textContent = 'Förbereder ljudet för delning …';
    try {
      const result = await shareLocalJob(job, (part, total) => {
        feedback.textContent = 'Delar ljud och text · block ' + part + ' av ' + total + ' …';
      });
      if (localJob !== job) return;
      const link = document.createElement('a');
      link.href = '/?job=' + result.job;
      link.textContent = 'Öppna den delade transkriberingen';
      feedback.replaceChildren('Ljud och text har delats. ', link);
    } catch (error) {
      if (localJob === job) feedback.textContent = error.message || 'Kunde inte dela jobbet.';
    } finally {
      share.disabled = remove.disabled = false;
    }
  };
  const copy = document.querySelector('#local-copy');
  const feedback = document.querySelector('#local-feedback');
  const transcript = document.querySelector('#local-copy-text');
  let worker;
  let runId = 0;

  function setBusy(busy) {
    document.body.classList.toggle('recording', busy);
    fileInput.disabled = busy;
    transcribe.disabled = busy || !fileInput.files.length;
    cancel.hidden = !busy;
  }

  function clearJob(message) {
    clearTimeout(localExpiryTimer);
    audio.pause();
    audio.removeAttribute('src');
    audio.load();
    if (localAudioUrl) URL.revokeObjectURL(localAudioUrl);
    localAudioUrl = undefined;
    localJob = undefined;
    localClipEnd = undefined;
    blocks.replaceChildren();
    displayed.clear();
    markedRows.clear();
    transcript.value = '';
    layout.hidden = true;
    form.hidden = false;
    progress.textContent = message;
    if (location.hash) history.replaceState(null, '', location.pathname);
  }

  function showSaved() {
    save.hidden = true;
    remove.hidden = false;
    share.hidden = !localJob.blocks.length || localJob.blocks.some(block => block.pendingTranscript);
    status.textContent = 'Sparad lokalt till ' + clock.format(localJob.expires) + '.';
    const {id, expires} = localJob;
    localExpiryTimer = setTimeout(() => {
      clearJob('Det lokala jobbet har gått ut.');
      localJobStorage.remove(id).catch(() => {});
    }, Math.max(0, expires - Date.now()));
  }

  function showJob(job) {
    localJob = job;
    document.querySelector('#local-privacy-label').textContent = job.tabRecording ? 'Lokalt webbläsarljud – bara för dig' : 'Lokal · bara för dig';
    save.hidden = false;
    remove.hidden = share.hidden = true;
    feedback.textContent = '';
    transcript.hidden = true;
    localAudioUrl = URL.createObjectURL(job.audio);
    audio.src = localAudioUrl;
    audio.preload = 'metadata';
    heading.textContent = 'Lokal fil: ' + (job.tabRecording ? browserAudioTitle(job.title) : job.title);
    status.textContent = 'Transkriberingen är klar.';
    transcript.value = job.text;
    copy.hidden = !job.text;
    if (job.text && !job.blocks.some(block => block.transcript)) transcript.hidden = false;
    actions.hidden = false;
    form.hidden = true;
    layout.hidden = false;
    player.hidden = false;
    renderJobBlocks({blocks: job.blocks});
    if (job.id) showSaved();
  }

  for (const event of ['play', 'pause', 'timeupdate', 'seeking', 'seeked', 'ended']) {
    audio.addEventListener(event, trackLocalPlayback);
  }
  audio.addEventListener('ended', () => { localClipEnd = undefined; });
  back.onclick = () => { localClipEnd = undefined; skip(-15); };
  forward.onclick = () => { localClipEnd = undefined; skip(15); };

  save.onclick = async () => {
    save.disabled = true;
    for (const row of displayed.values()) row.star.disabled = true;
    try {
      localJob = await localJobStorage.save(localJob);
      history.replaceState(null, '', '#local=' + encodeURIComponent(localJob.id));
      feedback.textContent = 'Jobbet visas på startsidan i den här webbläsaren.';
      showSaved();
    } catch {
      feedback.textContent = 'Kunde inte spara jobbet i den här webbläsaren.';
    } finally {
      save.disabled = false;
      for (const row of displayed.values()) row.star.disabled = false;
    }
  };

  remove.onclick = async () => {
    remove.disabled = true;
    try {
      await localJobStorage.remove(localJob.id);
      location.assign('/');
    } catch {
      feedback.textContent = 'Kunde inte radera det lokala jobbet.';
      remove.disabled = false;
    }
  };

  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(transcript.value);
      feedback.textContent = 'Texten är kopierad.';
    } catch {
      transcript.hidden = false;
      transcript.focus();
      transcript.select();
      feedback.textContent = 'Texten är markerad. Kopiera den med webbläsarens kopieringskommando.';
    }
  };

  fileInput.onchange = () => {
    progress.textContent = '';
    setBusy(false);
  };
  form.hidden = false;
  const id = new URLSearchParams(location.hash.slice(1)).get('local');
  if (id) {
    form.hidden = true;
    localJobStorage.get(id).then(job => {
      if (job) showJob(job);
      else clearJob('Det lokala jobbet finns inte längre i den här webbläsaren.');
    }).catch(() => clearJob('Kunde inte läsa det lokala jobbet.'));
  }

  function makeJob(file, data, duration) {
    const blockSeconds = 30;
    const timedBlocks = Array.from({ length: Math.ceil(duration / blockSeconds) }, () => []);
    let previousEnd = null;
    for (const chunk of data.chunks ?? []) {
      const text = chunk.text.trim();
      if (!text || !timedBlocks.length) continue;
      const [startTime, endTime] = chunk.timestamp ?? [];
      const offset = Number.isFinite(startTime) ? startTime : (previousEnd ?? 0);
      const index = Math.max(0, Math.min(timedBlocks.length - 1, Math.floor(offset / blockSeconds)));
      const paragraphs = timedBlocks[index];
      const last = paragraphs.at(-1);
      // Keep sentences intact and use longer pauses as paragraph breaks.
      if (last && (previousEnd === null || offset - previousEnd < 1.5)) {
        paragraphs[paragraphs.length - 1] = last + ' ' + text;
      } else {
        paragraphs.push(text);
      }
      previousEnd = Number.isFinite(endTime) ? endTime : offset;
    }

    const paragraphs = timedBlocks.flat();
    return {
      title: file.name,
      created: Date.now(),
      audio: file,
      text: paragraphs.length ? paragraphs.join('\n\n') : data.text,
      blocks: timedBlocks.map((parts, index) => {
        const start = index * blockSeconds;
        return {start, duration: Math.min(blockSeconds, duration - start), transcript: parts.join('\n\n'), bookmarked: false};
      }),
    };
  }

  transcribe.onclick = async () => {
    const file = fileInput.files[0];
    if (!file) return;
    const current = ++runId;
    setBusy(true);
    progress.textContent = 'Läser ljudfilen …';
    try {
      const samples = await readLocalAudio(file);
      if (current !== runId) return;
      const duration = samples.length / 16000;
      const task = worker ??= createLocalTranscriptionWorker();
      task.onmessage = ({data}) => {
        if (current !== runId) return;
        if (data.progress) {
          progress.textContent = data.progress;
          return;
        }
        setBusy(false);
        if (data.error) progress.textContent = data.error;
        else showJob(makeJob(file, data, duration));
      };
      task.onerror = error => {
        console.error('Livetext: transcription worker failed', error.message);
        if (current !== runId) return;
        task.terminate();
        worker = undefined;
        setBusy(false);
        progress.textContent = 'Talmodellen kunde inte starta.';
      };
      task.postMessage(samples, [samples.buffer]);
    } catch (error) {
      if (current !== runId) return;
      setBusy(false);
      progress.textContent = error.message?.startsWith('Webbläsaren')
        ? error.message : 'Ljudfilen kunde inte läsas. Prova en M4A-, MP3- eller WAV-fil.';
    }
  };

  cancel.onclick = () => {
    runId++;
    worker?.terminate();
    worker = undefined;
    setBusy(false);
    progress.textContent = 'Avbrutet.';
  };
}
