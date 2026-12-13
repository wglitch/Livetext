function initWatch() {
  const section = document.querySelector('#watch');
  const panels = document.querySelector('#watch-panels');
  const navigation = document.querySelector('#watch-jump');
  const message = document.querySelector('#watch-status');
  const frames = new Map();
  const ended = document.querySelector('#watch-ended');
  let selectedJob;
  let navigationKey;

  document.querySelector('#watch-player').append(player);
  section.hidden = false;
  loadHls();

  function latest(frame) {
    frame.following = true;
    frame.follow.disabled = true;
    frame.feed.scrollTop = frame.feed.scrollHeight;
  }

  function createFrame(job) {
    const panel = document.createElement('article');
    panel.className = 'watch-frame active-job';
    panel.id = 'watch-source-' + job.id;
    const header = document.createElement('header');
    const title = document.createElement('h3');
    title.id = panel.id + '-title';
    panel.setAttribute('aria-labelledby', title.id);
    const status = document.createElement('p');
    const actions = document.createElement('div');
    actions.className = 'watch-actions';
    const details = document.createElement('a');
    details.href = '/?job=' + job.id;
    details.textContent = 'Öppna transkriberingen';
    const follow = document.createElement('button');
    follow.type = 'button';
    follow.textContent = 'Till senaste';
    actions.append(details, follow);
    if (job.episode_url) {
      const listen = document.createElement('a');
      listen.href = job.episode_url;
      listen.target = '_blank';
      listen.rel = 'noopener';
      listen.textContent = job.channel === 'youtube' ? 'Öppna på YouTube' : 'Lyssna i SVT Play';
      listen.onclick = () => {
        requestedTime = null;
        audio.pause();
        restoreSound();
      };
      actions.append(listen);
    }
    const feed = document.createElement('div');
    feed.className = 'watch-feed';
    feed.tabIndex = 0;
    feed.setAttribute('role', 'region');
    feed.setAttribute('aria-labelledby', title.id);
    const rows = document.createElement('ol');
    feed.append(rows);
    const bookmarkFeedback = document.createElement('p');
    bookmarkFeedback.setAttribute('role', 'status');
    header.append(title, status, actions, bookmarkFeedback);
    panel.append(header, feed);
    panels.append(panel);
    const frame = {panel, title, status, bookmarkFeedback, feed, rows, follow, following: true, displayed: new Map()};
    follow.onclick = () => latest(frame);
    feed.addEventListener('scroll', () => {
      frame.following = feed.scrollHeight - feed.scrollTop - feed.clientHeight <= 12;
      follow.disabled = frame.following;
    }, {passive: true});
    latest(frame);
    return frame;
  }

  function listen(job, frame, start) {
    selectedJob = job.id;
    viewChannel = job.channel;
    viewTitle = job.title;
    displayed.clear();
    for (const [offset, row] of frame.displayed) displayed.set(offset, row);
    playBlock(job.channel, job.sources, start * 1000);
  }

  function mark(row, marked) {
    row.classList.toggle('bookmarked', marked);
    row.star.textContent = marked ? '★' : '☆';
    row.star.setAttribute('aria-pressed', String(marked));
  }

  function renderSentences(job, frame, row, block, sentences) {
    renderSentenceControls(row, block.start, sentences, {
      feedback: frame.bookmarkFeedback,
      save: (marked, index) => setSharedBookmark(job.id, block.start, marked, index),
      play(span, sentence) {
        const offset = sentence.offset ?? 0;
        if (hasArchivedAudio(job.channel)) {
          selectedJob = job.id;
          displayed.clear();
          return playSavedTab(job.id, block.start, offset);
        }
        if (job.channel === 'svt-test') {
          selectedJob = job.id;
          displayed.clear();
          return playSvtSentence(job.id, block, offset);
        }
        listen(job, frame, span.blockStart);
      },
      update(span) {
        queueSentencePlaybackLayout(span.parentElement);
      },
    });
  }

  function updateFrame(job, frame, version) {
    frame.title.textContent = job.title;
    frame.panel.classList.toggle('primary', job.primary);
    if (job.channel === 'tab-audio') frame.title.textContent = browserAudioTitle(job.title);
    const measurements = job.channel === 'youtube' ? youtubeTiming(job.blocks.at(-1), job.is_live) : '';
    frame.status.textContent = [job.primary ? 'Primär' : '', job.status, measurements].filter(Boolean).join(' · ');
    for (const block of job.blocks) {
      const sentences = block.sentences ? JSON.parse(block.sentences) : [];
      const existing = frame.displayed.get(block.start);
      if (existing) {
        if (!existing.sentences && sentences.length) renderSentences(job, frame, existing, block, sentences);
        else if (!existing.sentences && hasArchivedAudio(job.channel)) updateSharedBlockTranscript(existing, block);
        if (version === bookmarkVersion) existing.sentences?.forEach((span, index) => {
          if (span.getAttribute('aria-busy') === 'true') return;
          const marked = String(Boolean(sentences[index]?.bookmarked));
          if (span.getAttribute('aria-pressed') === marked) return;
          span.setAttribute('aria-pressed', marked);
          queueSentencePlaybackLayout(span.parentElement);
        });
        if (version === bookmarkVersion && !existing.star.disabled) mark(existing, Boolean(block.bookmarked));
        continue;
      }
      const row = document.createElement('li');
      const time = document.createElement('small');
      time.textContent = job.episode_url || hasArchivedAudio(job.channel) ? localTime(block.start) : clock.format(block.start * 1000);

      const text = document.createElement(hasArchivedAudio(job.channel) || sentences.length ? 'div' : 'p');
      text.textContent = block.music_filtered ? 'Musik filtrerad.' : block.transcript || 'Inget tal identifierades.';
      if (hasArchivedAudio(job.channel)) text.textContent = sharedBlockTranscript(block);
      row.transcript = text;
      row.append(time, text);
      if (sentences.length) renderSentences(job, frame, row, block, sentences);
      const actions = document.createElement('div');
      actions.className = 'block-actions';
      if (!job.episode_url && job.sources.length) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'listen';
        button.textContent = '▶ Lyssna';
        button.onclick = () => listen(job, frame, block.start);
        actions.append(button);
      }
      if (hasArchivedAudio(job.channel)) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'listen';
        button.textContent = '▶ Lyssna';
        button.onclick = () => {
          selectedJob = job.id;
          displayed.clear();
          playSavedTab(job.id, block.start);
        };
        actions.append(button);
      }
      if (hasArchivedAudio(job.channel) || Number.isFinite(block.audio_start) || job.svt_recording || (!job.episode_url && job.sources.length)) {
        actions.append(clipButton(job.id, block.start, job.channel, row, block.audio_start, block.duration));
      }
      const star = document.createElement('button');
      star.type = 'button';
      star.className = 'star';
      star.setAttribute('aria-label', 'Stjärnmärk blocket');
      row.star = star;
      mark(row, Boolean(block.bookmarked));
      star.onclick = async () => {
        star.disabled = true;
        try {
          const marked = star.getAttribute('aria-pressed') !== 'true';
          mark(row, await setSharedBookmark(job.id, block.start, marked));
          frame.bookmarkFeedback.textContent = '';
        } catch (error) {
          frame.bookmarkFeedback.textContent = error.message;
        } finally {
          star.disabled = false;
        }
      };
      actions.append(star);
      row.append(actions);
      frame.rows.append(row);
      frame.displayed.set(block.start, row);
      if (selectedJob === job.id) displayed.set(block.start, row);
    }
    if (!frame.following) return;
    while (frame.displayed.size > 60) {
      const [start, row] = frame.displayed.entries().next().value;
      row.remove();
      frame.displayed.delete(start);
      if (selectedJob === job.id) displayed.delete(start);
    }
    latest(frame);
  }

  async function refresh() {
    try {
      const version = bookmarkVersion;
      const response = await fetch('/watch-state');
      if (!response.ok) throw new Error();
      const jobs = await response.json();
      const active = new Set(jobs.map(job => job.id));
      for (const [id, frame] of frames) {
        if (active.has(id)) continue;
        const notice = document.createElement('p');
        const link = document.createElement('a');
        link.href = '/?job=' + id;
        link.textContent = 'Öppna transkriberingen';
        notice.append('Transkriberingen av ' + frame.title.textContent + ' har avslutats. ', link);
        ended.prepend(notice);
        while (ended.childElementCount > 3) ended.lastElementChild.remove();
        frame.panel.remove();
        frames.delete(id);
        if (selectedJob === id) {
          requestedTime = null;
          seekingToBlock = false;
          canTrackPlayback = false;
          audio.pause();
          restoreSound();
          displayed.clear();
          selectedJob = undefined;
          player.hidden = true;
        }
      }
      for (const job of jobs) {
        if (!frames.has(job.id)) frames.set(job.id, createFrame(job));
        updateFrame(job, frames.get(job.id), version);
      }
      const key = JSON.stringify(jobs.map(({id, title}) => [id, title]));
      if (key !== navigationKey) {
        navigationKey = key;
        navigation.replaceChildren(...jobs.map(job => {
          const link = document.createElement('a');
          link.href = '#watch-source-' + job.id;
          link.textContent = job.channel === 'tab-audio' ? browserAudioTitle(job.title) : job.title;
          return link;
        }));
      }
      message.textContent = jobs.length ? '' : 'Inga transkriberingar pågår. Starta en källa från startsidan.';
      updatePlayingBlock();
    } catch {
      message.textContent = 'Kunde inte uppdatera bevakningen. Försöker igen …';
    } finally {
      setTimeout(refresh, 3000);
    }
  }

  refresh();
}

initWatch();
