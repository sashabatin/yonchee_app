// One step of a template run against the bot in Telegram Web K.
//
// Before the first step, say which chat is expected, so a run never lands in
// another chat by mistake:
//   browser_evaluate: () => { window.__botTitle = '<title of the bot chat>'; }
//
// Call order for each file:
//   1. this snippet (first time: it only opens the file chooser),
//   2. browser_file_upload with the file path,
//   3. this snippet again: it confirms the "send" popup, waits for the bot's voice
//      message, returns what the bot wrote, and opens the chooser for the next file.
// After the last file, cancel the pending chooser with browser_file_upload (no paths)
// and read the answers: browser_evaluate with () => window.__results.
//
// Why the chooser is opened here and filled by browser_file_upload: the MCP server
// takes over every file chooser as a "modal state"; a snippet that waits for the
// chooser itself is cut off mid-run.
async (page) => {
  const { title, expected } = await page.evaluate(() => ({
    title: document.querySelector('.chat.active .peer-title')?.innerText,
    expected: window.__botTitle,
  }));
  if (!expected) return { abort: 'set window.__botTitle to the title of the bot chat first' };
  if (title !== expected) return { abort: 'wrong chat: ' + title };

  const lastMid = () => page.evaluate(() => Math.max(0, ...[...document.querySelectorAll('.chat.active .bubbles .bubble')].map(b => +b.dataset.mid || 0)));
  const openChooser = async () => {
    await page.evaluate((m) => { window.__before = m; }, await lastMid());
    await page.click('.chat.active .attach-file');
    await page.waitForTimeout(500);
    const kind = await page.evaluate(() => window.__nextKind || 'photo');
    const label = kind === 'doc' ? /Document|Файл|Документ/ : /Photo or Video|Фото или видео/;
    page.locator('.btn-menu-item', { hasText: label }).first().click().catch(() => {});
    await page.waitForTimeout(2500);
  };

  const popup = await page.$('.popup-new-media');
  if (!popup) { await openChooser(); return { opened: true }; }

  await page.waitForTimeout(600);
  const before = await page.evaluate(() => window.__before);
  const t0 = Date.now();
  await page.click('.popup-new-media .btn-primary');
  const read = () => page.evaluate((b) => [...document.querySelectorAll('.chat.active .bubbles .bubble[data-mid]')]
    .filter(e => +e.dataset.mid > b && !e.classList.contains('is-out'))
    .map(e => ({
      mid: +e.dataset.mid,
      voice: !!e.querySelector('.audio'),
      dur: (e.querySelector('.audio-time')?.innerText || '').trim(),
      text: (e.querySelector('.message')?.innerText || '').slice(0, 80).replace(/\n/g, ' | '),
      buttons: [...e.querySelectorAll('.reply-markup-button')].map(x => x.innerText.trim()),
    })).sort((x, y) => x.mid - y.mid), before);

  let voiceAt = null, last = [];
  for (let i = 0; i < 150; i++) {
    await page.waitForTimeout(1000);
    last = await read();
    if (!voiceAt && last.some(m => m.voice)) voiceAt = Math.round((Date.now() - t0) / 1000);
    if (voiceAt && (Date.now() - t0) / 1000 > voiceAt + 5) break;
    if (!voiceAt && last.some(m => m.buttons.length)) break;        // the bot asks something
    // No other early exit: after a few idle minutes the container is asleep
    // and the first answer can take a minute (cold start).
  }
  const out = {
    voiceAt,
    bot: last.map(m => m.voice ? '[voice ' + m.dur + ']' : m.text.slice(0, 46)).slice(0, 3),
    buttons: last.flatMap(m => m.buttons).slice(0, 8),
  };
  // The tool drops the return value while a file chooser is open, so every
  // result is also kept in the page: read window.__results at the end.
  await page.evaluate((o) => { (window.__results = window.__results || []).push(o); }, out);
  await openChooser();
  return out;
}
