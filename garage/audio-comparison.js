function comparisonWords(transcript) {
  const chunks = transcript.chunks?.length ? transcript.chunks : [{text: transcript.text}];
  let time = 0;
  return chunks.flatMap(chunk => {
    if (Number.isFinite(chunk.timestamp?.[0])) time = chunk.timestamp[0];
    return (chunk.text.match(/\S+/gu) ?? []).flatMap(text => {
      const key = text.normalize('NFKC').toLocaleLowerCase('sv-SE').replace(/[^\p{L}\p{N}]/gu, '');
      return key ? [{text, key, time}] : [];
    });
  });
}

function compareWords(reference, version) {
  let first = 0;
  let leftEnd = reference.length;
  let rightEnd = version.length;
  while (first < leftEnd && first < rightEnd && reference[first].key === version[first].key) first++;
  while (leftEnd > first && rightEnd > first && reference[leftEnd - 1].key === version[rightEnd - 1].key) {
    leftEnd--;
    rightEnd--;
  }

  const rows = leftEnd - first + 1;
  const columns = rightEnd - first + 1;
  const changes = [];
  let change;

  function add(at, left, right) {
    if (!change) {
      change = {at, left: [], right: [], coarse: false};
      changes.push(change);
    }
    if (left) change.left.push(left);
    if (right) change.right.push(right);
  }

  if (rows * columns > 12_000_000) {
    add(first);
    change.left = reference.slice(first, leftEnd);
    change.right = version.slice(first, rightEnd);
    change.coarse = true;
    return changes;
  }

  const lengths = new Uint16Array(rows * columns);
  for (let i = rows - 2; i >= 0; i--) {
    for (let j = columns - 2; j >= 0; j--) {
      const index = i * columns + j;
      lengths[index] = reference[first + i].key === version[first + j].key
        ? 1 + lengths[index + columns + 1]
        : Math.max(lengths[index + columns], lengths[index + 1]);
    }
  }

  let i = 0;
  let j = 0;
  while (i < rows - 1 || j < columns - 1) {
    const left = i < rows - 1 ? reference[first + i] : undefined;
    const right = j < columns - 1 ? version[first + j] : undefined;
    const index = i * columns + j;
    if (left && right && left.key === right.key) {
      change = undefined;
      i++;
      j++;
    } else if (left && (!right || lengths[index + columns] >= lengths[index + 1])) {
      add(first + i, left);
      i++;
    } else {
      add(first + i, undefined, right);
      j++;
    }
  }
  return changes;
}

function initAudioComparison() {
  const find = id => document.querySelector('#comparison-' + id);
  const input = find('file');
  const list = find('files');
  const start = find('start');
  const cancel = find('cancel');
  const status = find('status');
  const results = find('results');
  const referenceSelect = find('reference');
  const versionSelect = find('version');
  const previous = find('previous');
  const exact = find('exact');
  const next = find('next');
  const player = find('player');
  const summary = find('summary');
  const differences = find('differences');
  const files = [];
  let versions = [];
  let worker;
  let rejectPending;
  let run = 0;
  let busy = false;
  let audioUrl;
  let playingVersion;
  let activeDifference = -1;
  let changeRows = [];

  function releaseAudio() {
    player.pause();
    player.removeAttribute('src');
    player.load();
    player.hidden = true;
    if (audioUrl) URL.revokeObjectURL(audioUrl);
    audioUrl = undefined;
    playingVersion = undefined;
  }

  function resetResults() {
    releaseAudio();
    versions = [];
    results.hidden = true;
    differences.replaceChildren();
  }

  function renderFiles() {
    list.replaceChildren();
    for (const [index, file] of files.entries()) {
      const row = document.createElement('li');
      row.textContent = file.name;
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = 'Ta bort';
      remove.setAttribute('aria-label', 'Ta bort ' + file.name);
      remove.disabled = busy;
      remove.onclick = () => {
        files.splice(index, 1);
        resetResults();
        status.textContent = '';
        renderFiles();
      };
      row.append(remove);
      list.append(row);
    }
    input.disabled = busy || files.length === 5;
    start.disabled = busy || files.length < 2;
    cancel.hidden = !busy;
  }

  input.onchange = () => {
    const available = 5 - files.length;
    const selected = [...input.files];
    if (!selected.length) return;
    files.push(...selected.slice(0, available));
    input.value = '';
    resetResults();
    renderFiles();
    status.textContent = selected.length > available ? 'Högst fem filer kan jämföras åt gången.' : '';
  };

  function transcribeSamples(samples, label) {
    worker ??= createLocalTranscriptionWorker();
    return new Promise((resolve, reject) => {
      rejectPending = reject;
      worker.onmessage = ({data}) => {
        if (data.progress) {
          status.textContent = label + ' · ' + data.progress;
          return;
        }
        rejectPending = undefined;
        if (data.error) reject(new Error(data.error));
        else resolve(data);
      };
      worker.onerror = () => {
        rejectPending = undefined;
        reject(new Error('Talmodellen kunde inte starta.'));
      };
      worker.postMessage(samples, [samples.buffer]);
    });
  }

  function stopWorker() {
    worker?.terminate();
    worker = undefined;
    rejectPending?.(new Error('Avbrutet.'));
    rejectPending = undefined;
  }

  start.onclick = async () => {
    const current = ++run;
    resetResults();
    busy = true;
    renderFiles();
    try {
      const completed = [];
      for (const [index, file] of files.entries()) {
        const label = 'Fil ' + (index + 1) + ' av ' + files.length + ' · ' + file.name;
        status.textContent = label + ' · Läser ljudfilen …';
        const samples = await readLocalAudio(file);
        if (current !== run) return;
        const transcript = await transcribeSamples(samples, label);
        if (current !== run) return;
        const words = comparisonWords(transcript);
        completed.push({file, words, searchable: ' ' + words.map(word => word.key).join(' ') + ' '});
      }
      versions = completed;
      stopWorker();
      referenceSelect.replaceChildren(...versionOptions());
      updateVersionOptions();
      results.hidden = false;
      status.textContent = '';
      renderComparison();
    } catch (error) {
      if (current !== run) return;
      stopWorker();
      status.textContent += ' ' + (error.message || 'Kunde inte jämföra ljudfilerna.');
    } finally {
      if (current === run) {
        busy = false;
        renderFiles();
      }
    }
  };

  cancel.onclick = () => {
    run++;
    stopWorker();
    busy = false;
    renderFiles();
    status.textContent = 'Avbrutet.';
  };

  function versionOptions(excluded = -1) {
    return versions.flatMap(({file}, index) => {
      if (index === excluded) return [];
      return [new Option((index + 1) + '. ' + file.name, index)];
    });
  }

  function updateVersionOptions() {
    const selected = versionSelect.value;
    versionSelect.replaceChildren(...versionOptions(Number(referenceSelect.value)));
    if ([...versionSelect.options].some(option => option.value === selected)) versionSelect.value = selected;
  }

  function playExcerpt(version, time) {
    if (playingVersion !== version) {
      releaseAudio();
      audioUrl = URL.createObjectURL(version.file);
      player.src = audioUrl;
      playingVersion = version;
    }
    player.hidden = false;
    player.currentTime = time;
    player.play().catch(error => {
      if (error.name !== 'AbortError') status.textContent = 'Kunde inte spela upp ljudet.';
    });
  }

  function excerpt(version, words, tag, label) {
    const cell = document.createElement('div');
    if (!words.length) return cell;
    const line = document.createElement('p');
    const text = document.createElement(tag);
    text.textContent = words.map(word => word.text).join(' ');
    line.append(text);
    const listen = document.createElement('button');
    listen.type = 'button';
    listen.className = 'diff-listen';
    listen.textContent = '▶ ' + localTime(words[0].time);
    listen.setAttribute('aria-label', 'Lyssna i ' + label + ' vid ' + localTime(words[0].time));
    listen.onclick = () => playExcerpt(version, words[0].time);
    cell.append(line, listen);
    return cell;
  }

  function appendReference(words) {
    if (!words.length) return;
    const row = document.createElement('li');
    row.className = 'diff-columns diff-context';
    const column = document.createElement('div');
    let paragraph = [];
    for (const word of words) {
      paragraph.push(word.text);
      if (paragraph.length >= 50 && /[.!?]["»”]?$/.test(word.text)) {
        appendParagraph();
      }
    }
    appendParagraph();
    row.append(column);
    differences.append(row);

    function appendParagraph() {
      if (!paragraph.length) return;
      const text = document.createElement('p');
      text.textContent = paragraph.join(' ');
      column.append(text);
      paragraph = [];
    }
  }

  function matchingVersions(words, label) {
    const line = document.createElement('small');
    const phrase = ' ' + words.map(word => word.key).join(' ') + ' ';
    const matches = versions.flatMap((version, index) =>
      version.searchable.includes(phrase) ? [(index + 1) + '. ' + version.file.name] : []);
    line.textContent = label + ' hittades i transkriberingarna för ' + matches.join(', ') + '.';
    return line;
  }

  function renderComparison() {
    releaseAudio();
    const reference = versions[Number(referenceSelect.value)];
    const version = versions[Number(versionSelect.value)];
    const allChanges = compareWords(reference.words, version.words);
    const changes = exact.checked ? allChanges : allChanges.filter(change => {
      if (change.coarse || change.left.length !== 1 || change.right.length !== 1) return true;
      const initial = change.left[0].key[0];
      return !/\p{L}/u.test(initial) || initial !== change.right[0].key[0];
    });
    const hidden = allChanges.length - changes.length;
    differences.replaceChildren();
    activeDifference = -1;
    const empty = [reference, version].filter(item => !item.words.length).map(item => item.file.name);
    summary.textContent = empty.length ? 'Inget tal identifierades i ' + empty.join(' och ') + '. ' : '';
    summary.textContent += changes.length ? changes.length + ' skillnader i texten.' : 'Inga skillnader i den transkriberade ordalydelsen.';
    changeRows = [];
    let cursor = 0;
    if (hidden) summary.textContent += ' ' + hidden + ' små ordskillnader dolda.';
    for (const change of changes) {
      appendReference(reference.words.slice(cursor, change.at));
      const row = document.createElement('li');
      row.tabIndex = -1;
      row.className = 'diff-change';
      row.setAttribute('aria-label', change.coarse ? 'Större skillnad, kontrollera i ljudet'
        : change.left.length && change.right.length ? 'Ändrat'
        : change.left.length ? 'Borttaget' : 'Tillagt');
      const columns = document.createElement('div');
      columns.className = 'diff-columns';
      columns.append(excerpt(reference, change.left, 'del', 'referensen'),
        excerpt(version, change.right, 'ins', 'jämförelsefilen'));
      row.append(columns);
      if (versions.length > 2) {
        const details = document.createElement('details');
        const label = document.createElement('summary');
        label.textContent = 'Visas i versionerna';
        details.append(label);
        if (change.left.length) details.append(matchingVersions(change.left, 'Referenstexten'));
        if (change.right.length) details.append(matchingVersions(change.right, 'Tillägget'));
        row.append(details);
      }
      differences.append(row);
      changeRows.push(row);
      cursor = change.at + change.left.length;
    }
    appendReference(reference.words.slice(cursor));
    updateNavigation();
  }

  function updateNavigation() {
    previous.disabled = activeDifference <= 0;
    next.disabled = activeDifference + 1 >= changeRows.length;
  }

  function jump(direction) {
    activeDifference += direction;
    const row = changeRows[activeDifference];
    row.scrollIntoView({block: 'start'});
    row.focus({preventScroll: true});
    updateNavigation();
  }

  previous.onclick = () => jump(-1);
  next.onclick = () => jump(1);
  referenceSelect.onchange = () => {
    updateVersionOptions();
    renderComparison();
  };
  versionSelect.onchange = renderComparison;
  exact.onchange = renderComparison;
  document.querySelector('#comparison').hidden = false;
}

initAudioComparison();
