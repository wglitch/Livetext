function initWatch() {
  const section = document.querySelector('#watch');
  const panels = document.querySelector('#watch-panels');
  const navigation = document.querySelector('#watch-jump');
  const message = document.querySelector('#watch-status');
  const frames = new Map();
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
    panel.className = 'watch-frame';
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
    details.textContent = 'Öppna jobbet';
    const follow = document.createElement('button');
    follow.type = 'button';
    follow.textContent = 'Till senaste';
    actions.append(details, follow);
    if (job.episode_url) {
      const listen = document.createElement('a');
      listen.href = job.episode_url;
      listen.target = '_blank';
      listen.rel = 'noopener';
      listen.textContent = 'Lyssna i SVT Play';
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
    header.append(title, status, actions);
    panel.append(header, feed);
    panels.append(panel);
    const frame = {panel, title, status, feed, rows, follow, following: true, displayed: new Map()};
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

  function updateFrame(job, frame) {
    frame.title.textContent = job.title;
    frame.panel.classList.toggle('primary', job.primary);
    frame.status.textContent = (job.primary ? 'Primär · ' : '') + job.status;
    for (const block of job.blocks) {
      const existing = frame.displayed.get(block.start);
      if (existing) {
        existing.classList.toggle('bookmarked', Boolean(block.bookmarked));
        continue;
      }
      const row = document.createElement('li');
      const time = document.createElement('small');
      time.textContent = job.episode_url ? localTime(block.start) : clock.format(block.start * 1000);
      row.classList.toggle('bookmarked', Boolean(block.bookmarked));
      const text = document.createElement('p');
      text.textContent = block.music_filtered ? 'Musik filtrerad.' : block.transcript || 'Inget tal identifierades.';
      row.append(time, text);
      if (!job.episode_url && job.sources.length) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = '▶ Lyssna';
        button.onclick = () => listen(job, frame, block.start);
        row.append(button);
      }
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
      const response = await fetch('/watch-state');
      if (!response.ok) throw new Error();
      const jobs = await response.json();
      const active = new Set(jobs.map(job => job.id));
      for (const [id, frame] of frames) {
        if (active.has(id)) continue;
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
        updateFrame(job, frames.get(job.id));
      }
      const key = JSON.stringify(jobs.map(({id, title}) => [id, title]));
      if (key !== navigationKey) {
        navigationKey = key;
        navigation.replaceChildren(...jobs.map(job => {
          const link = document.createElement('a');
          link.href = '#watch-source-' + job.id;
          link.textContent = job.title;
          return link;
        }));
      }
      message.textContent = jobs.length ? '' : 'Inga livesändningar pågår. Starta en källa från startsidan.';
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
